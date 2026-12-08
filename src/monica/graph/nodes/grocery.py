"""Grocery Calculator node.

Four stages, in order:

1. **Resolve** each cook session's recipe at its batch scale, so household
   modifications and the 2x multiplier are already applied.
2. **Aggregate** identical ingredients across recipes, summing where units allow
   and keeping provenance for every line.
3. **Subtract pantry** stock, and drop assumed staples.
4. **Split into order windows** by which cook session needs the ingredient and
   when that cook happens.

Stage 4 is the part specific to this household: two shops a week, each covering
four days, so an ingredient needed for Thursday's cook belongs in Wednesday's
order - not Sunday's, where it would sit rotting for four days.
"""

from __future__ import annotations

from datetime import date, timedelta
from itertools import pairwise

from ...ingestion.normalize import categorize
from ...ingredients import is_specialty
from ...models import (
    EditAction,
    GroceryCategory,
    GroceryEdit,
    GroceryLine,
    GroceryList,
    OrderWindow,
    PantryDraw,
    PantryItem,
    PantrySnapshot,
    Quantity,
    Recipe,
    ResolvedRecipe,
    sum_quantities,
)
from ..state import PlanningState, TraceEvent, recipe_lookup

#: Categories whose contents degrade fast enough that they should ride in the
#: order closest to the cook that needs them, rather than the earliest possible
#: one. Deciding by category beats a list of name substrings: "shiitake
#: mushrooms" is produce whether or not anyone remembered to add "mushroom" to a
#: keyword list.
PERISHABLE_CATEGORIES = frozenset(
    {
        GroceryCategory.PRODUCE,
        GroceryCategory.SEAFOOD,
        GroceryCategory.MEAT,
        GroceryCategory.PREPARED,
        GroceryCategory.BAKERY,
        GroceryCategory.DAIRY,
        GroceryCategory.DAIRY_ALTERNATIVE,
    }
)


def _is_perishable(line: GroceryLine) -> bool:
    return line.category in PERISHABLE_CATEGORIES


def _aggregate(
    resolved: list[tuple[ResolvedRecipe, date]],
) -> dict[str, dict]:
    """Group ingredient lines by key, retaining every contributing source."""
    groups: dict[str, dict] = {}
    for recipe, cook_day in resolved:
        for ingredient in recipe.ingredients:
            entry = groups.setdefault(
                ingredient.key,
                {
                    "name": ingredient.name,
                    "category": ingredient.category,
                    "quantities": [],
                    "recipes": [],
                    "raw": [],
                    "earliest_cook": cook_day,
                    "assumed_staple": ingredient.assumed_staple,
                },
            )
            entry["quantities"].append(ingredient.quantity)
            entry["recipes"].append(recipe.title)
            entry["raw"].append(ingredient.raw_text)
            entry["earliest_cook"] = min(entry["earliest_cook"], cook_day)
    return groups


def _subtract_pantry(
    key: str, combined: list[Quantity], pantry: PantrySnapshot, on: date
) -> tuple[list[Quantity], Quantity | None]:
    """Remove what is already in the house. Returns (still_needed, drawn).

    `drawn` is what this week will use up - the lesser of the need and the
    stock - not everything on hand: needing 1 lb of a 10 lb stock leaves 9.
    Stock that expires before the cook is not counted at all.
    """
    on_hand = pantry.available(key, on)
    if on_hand is None or not on_hand.is_measurable:
        return combined, None

    remaining: list[Quantity] = []
    drawn: Quantity | None = None
    for quantity in combined:
        if drawn is None and quantity.can_add(on_hand):
            short = quantity - on_hand
            drawn = quantity - short
            if short.amount and short.amount > 0:
                remaining.append(short)
        else:
            remaining.append(quantity)
    return remaining, drawn


def _unverified_note(item: PantryItem, drawn: Quantity) -> str:
    checked = f"last checked {item.verified_on:%b %-d}" if item.verified_on else "never checked"
    return f"counting on {drawn.humanized()} in the {item.location.value}, {checked}"


def build_grocery_node(recipes_by_id: dict[str, Recipe] | None = None):
    def grocery_calculator(state: PlanningState) -> dict:
        plan = state["plan"]
        household = state["household"]
        pantry: PantrySnapshot = state.get("pantry") or PantrySnapshot(captured_at=plan.week_start)
        lookup = recipes_by_id or recipe_lookup(state)

        # 1. resolve -----------------------------------------------------
        resolved: list[tuple[ResolvedRecipe, date]] = []
        for session in plan.cook_sessions:
            # The side is cooked with the main, at the same scale.
            for recipe_id in (session.recipe_id, session.side_recipe_id):
                recipe = lookup.get(recipe_id) if recipe_id else None
                if recipe is None:
                    continue
                resolved.append((recipe.resolved(session.scale), session.day))

        # Accompaniments are part of the shop even though they are not recipe
        # ingredients - the bread that makes a salad into dinner still has to be
        # bought, or remembered as deliberately not bought.
        accompaniments: dict[str, dict] = {}
        for session in plan.cook_sessions:
            recipe = lookup.get(session.recipe_id)
            if recipe is None:
                continue
            for item in recipe.serve_with:
                entry = accompaniments.setdefault(
                    item.strip().lower(),
                    {"name": item, "recipes": [], "day": session.day},
                )
                entry["recipes"].append(recipe.title)
                entry["day"] = min(entry["day"], session.day)

        # 2. aggregate ---------------------------------------------------
        groups = _aggregate(resolved)

        # 3. pantry subtraction + staples --------------------------------
        never = {n.lower() for n in household.never_order}
        lines: list[GroceryLine] = []
        excluded: list[str] = []
        draws: list[PantryDraw] = []

        for key, entry in groups.items():
            if any(term in key for term in never):
                excluded.append(f"{entry['name']} - on the never-order list")
                continue
            if entry["assumed_staple"] or pantry.is_assumed_staple(key):
                excluded.append(f"{entry['name']} - assumed pantry staple")
                continue

            needed, unmergeable = sum_quantities(entry["quantities"])
            combined, drawn = _subtract_pantry(key, needed, pantry, entry["earliest_cook"])

            # Stock nobody has looked at lately is a belief, not a fact. It is
            # still counted - the draw is recorded either way - but the line
            # stays on the list for a human to strike, rather than vanishing.
            item = pantry.item(key)
            doubtful = bool(
                drawn
                and item
                and item.is_unverified(plan.week_start, household.pantry_verify_days)
            )
            if drawn:
                draws.append(PantryDraw(name=item.name if item else entry["name"], quantity=drawn))

            if not combined and not unmergeable and not doubtful:
                excluded.append(f"{entry['name']} - fully covered by pantry stock")
                continue

            notes = []
            if len(combined) > 1:
                notes.append("units could not be merged")
            if doubtful:
                notes.append(_unverified_note(item, drawn))
                if not combined:
                    notes.append("buy only if it is not there")
            # A fully covered but doubtful line shows the whole need, so that
            # "it is not there" leaves the human with the right amount to buy.
            quantities = combined or ([drawn] if doubtful else []) or [Quantity.unspecified()]
            for quantity in quantities:
                lines.append(
                    GroceryLine(
                        name=entry["name"],
                        quantity=quantity,
                        category=entry["category"],
                        needed_for=sorted(set(entry["recipes"])),
                        source_lines=entry["raw"],
                        pantry_covered=drawn,
                        needs_review=len(combined) > 1 or doubtful,
                        specialty=is_specialty(entry["name"]),
                        note="; ".join(notes),
                    )
                )

        for key, entry in accompaniments.items():
            if any(term in key for term in never):
                excluded.append(f"{entry['name']} - on the never-order list (serve alongside anyway)")
                continue
            if pantry.is_assumed_staple(key):
                excluded.append(f"{entry['name']} - assumed on hand")
                continue
            lines.append(
                GroceryLine(
                    name=entry["name"],
                    quantity=Quantity.unspecified(),
                    category=categorize(entry["name"]),
                    needed_for=sorted(set(entry["recipes"])),
                    note="to serve alongside",
                )
            )
            groups.setdefault(entry["name"], {"name": entry["name"], "earliest_cook": entry["day"]})

        # staple cadence lines
        for staple in pantry.due_staples(plan.week_start):
            stale = staple.is_stale(plan.week_start)
            note = f"recurring, about every {staple.cadence_days} days"
            if stale:
                last = (
                    f"last recorded {staple.last_purchased:%b %-d}"
                    if staple.last_purchased
                    else "no purchase on record"
                )
                note += f"; {last} - still wanted?"
            lines.append(
                GroceryLine(
                    name=staple.name,
                    quantity=staple.quantity_per_purchase,
                    category=staple.category,
                    from_staple_rule=True,
                    product_hint=staple.product,
                    needs_review=stale,
                    note=note,
                )
            )

        # 4. split into order windows -------------------------------------
        order_dates = household.store.next_order_dates(
            plan.week_start, count=max(1, 7 // household.store.order_covers_days + 1)
        )
        windows = _build_windows(order_dates, plan, household)
        _assign_lines(lines, windows, groups)

        grocery = GroceryList(
            week_start=plan.week_start,
            orders=windows,
            excluded=sorted(excluded),
            pantry_draws=draws,
        )
        # 5. the human's changes, on top of whatever this pass calculated ----
        edits = state.get("grocery_edits", [])
        unapplied = apply_edits(grocery, edits)
        grocery.unapplied_edits = unapplied

        return {
            "grocery_list": grocery,
            "trace": [
                TraceEvent(
                    node="grocery_calculator",
                    summary=(
                        f"{len(grocery.all_lines)} lines across {len(windows)} orders; "
                        f"{len(excluded)} excluded; {len(grocery.review_needed)} need review; "
                        f"{len(grocery.specialty)} specialty; "
                        f"{len(draws)} drawn from pantry"
                    ),
                    detail={
                        "excluded": excluded,
                        "pantry_draws": [f"{d.quantity.humanized()} {d.name}" for d in draws],
                        "edits": [e.describe() for e in edits],
                        "edits_not_applied": unapplied,
                    },
                )
            ],
        }

    return grocery_calculator


def _build_windows(order_dates, plan, household) -> list[OrderWindow]:
    windows: list[OrderWindow] = []
    span = household.store.order_covers_days
    week_end = plan.week_start + timedelta(days=6)

    for index, placed in enumerate(order_dates):
        covers_end = min(placed + timedelta(days=span - 1), week_end)
        if placed > week_end:
            break
        windows.append(
            OrderWindow(
                index=index, place_on=placed, covers_start=placed, covers_end=covers_end
            )
        )

    # Trim overlap: each window ends where the next begins.
    for earlier, later in pairwise(windows):
        earlier.covers_end = min(earlier.covers_end, later.covers_start - timedelta(days=1))
    return windows


def _assign_lines(lines: list[GroceryLine], windows: list[OrderWindow], groups: dict) -> None:
    """Place each line in the latest order that still precedes its cook day.

    Perishables go to the order immediately before they are needed; everything
    else goes as early as possible so the first shop carries the bulk.
    """
    if not windows:
        return

    by_name = {entry["name"]: entry for entry in groups.values()}

    for line in lines:
        # Specialty items keep for months and come from a different shop, so
        # they ride in the first order and are rendered apart from it.
        if line.from_staple_rule or line.specialty:
            windows[0].lines.append(line)
            continue

        entry = by_name.get(line.name)
        cook_day = entry["earliest_cook"] if entry else windows[0].covers_start

        eligible = [w for w in windows if w.place_on <= cook_day]
        if not eligible:
            windows[0].lines.append(line)
            continue

        target = eligible[-1] if _is_perishable(line) else eligible[0]
        target.lines.append(line)


def find_lines(grocery: GroceryList, name: str) -> list[GroceryLine]:
    """Lines a human means by `name`: the same name, else the one line whose
    name contains it or is contained in it. Two candidates is ambiguous and
    matches nothing - guessing which chicken they meant is how the wrong line
    disappears."""
    wanted = name.strip().lower()
    lines = grocery.all_lines
    exact = [line for line in lines if line.name.strip().lower() == wanted]
    if exact:
        return exact
    loose = [line for line in lines
             if wanted in line.name.lower() or line.name.lower() in wanted]
    return loose if len({line.name.lower() for line in loose}) == 1 else []


def apply_edits(grocery: GroceryList, edits: list[GroceryEdit]) -> list[str]:
    """Apply in order, in place. Returns the edits that no longer match anything
    - a swap can take away the dish a line was for - so they can be reported
    rather than silently dropped."""
    unapplied: list[str] = []
    for edit in edits:
        if edit.action is EditAction.ADD:
            if not grocery.orders:
                unapplied.append(edit.describe())
                continue
            index = min(edit.order or 0, len(grocery.orders) - 1)
            window = grocery.orders[index]
            quantity = edit.quantity or Quantity.unspecified()
            same = [line for line in window.lines if line.name.lower() == edit.name.lower()]
            if same:
                merged, conflicts = sum_quantities([same[0].quantity, quantity])
                if len(merged) == 1 and not conflicts:
                    same[0].quantity = merged[0]
                    same[0].note = "; ".join(filter(None, [same[0].note, "amount added by you"]))
                    continue
            window.lines.append(GroceryLine(
                name=edit.name, quantity=quantity, category=categorize(edit.name),
                note="added by you",
            ))
            continue

        lines = find_lines(grocery, edit.name)
        if not lines:
            unapplied.append(edit.describe())
            continue
        if edit.action is EditAction.SET:
            keep = lines[0]
            keep.quantity = edit.quantity or keep.quantity
            keep.needs_review = False
            keep.note = "amount set by you"
            lines = lines[1:]
        for window in grocery.orders:
            window.lines = [line for line in window.lines if not any(line is gone for gone in lines)]
        if edit.action is EditAction.REMOVE:
            grocery.excluded.append(f"{lines[0].name} - removed by you")
        elif edit.action is EditAction.HAVE:
            grocery.excluded.append(f"{lines[0].name} - you have it; assumed in the pantry")
        if edit.action is EditAction.SET and edit.order is not None and grocery.orders:
            target = grocery.orders[min(edit.order, len(grocery.orders) - 1)]
            for window in grocery.orders:
                if keep in window.lines and window is not target:
                    window.lines.remove(keep)
                    target.lines.append(keep)
    grocery.excluded.sort()
    return unapplied
