"""Message rendering. Kept apart from handlers so it is unit-testable.

Messages are Telegram HTML, and every value that comes from data - a recipe
title, an ingredient line, the plan's rationale, a note - goes through `_e`.
They used to be Markdown, where an underscore in `sheet_pan` or a title opened
an italic that never closed: Telegram then rejected the whole message, and the
recipe preview (or the weekly approval) simply never arrived. Markdown cannot
escape reliably inside bold or italic; HTML can.
"""

from __future__ import annotations

from html import escape

from ...models import Concern, GroceryEdit, GroceryList, MealPlan, Recipe


def _e(value) -> str:
    return escape(str(value), quote=False)


def _b(value) -> str:
    return f"<b>{_e(value)}</b>"


def _i(value) -> str:
    return f"<i>{_e(value)}</i>"


def render_plan(plan: MealPlan, recipes: dict[str, Recipe]) -> str:
    lines = [_b(f"Week of {plan.week_start:%b %-d}"), ""]
    sides = {s.id: s.side_recipe_id for s in plan.cook_sessions if s.side_recipe_id}
    for meal in plan.meals:
        title = recipes[meal.recipe_id].title if meal.recipe_id in recipes else meal.note
        marker = {"cook": "\N{FIRE}", "leftover": "\N{CLOCKWISE OPEN CIRCLE ARROW}", "flex": "\N{FORK AND KNIFE}"}[
            meal.kind.value
        ]
        suffix = ""
        recipe = recipes.get(meal.recipe_id) if meal.recipe_id else None
        if recipe and recipe.serve_with:
            suffix = "  " + _i(f"(with {', '.join(recipe.serve_with)})")
        side_id = sides.get(meal.cook_session_id or "")
        if side_id:
            side = recipes[side_id].title if side_id in recipes else side_id
            suffix += f"\n      \N{LEAFY GREEN} {_i('+ ' + side)}"
        lines.append(f"{marker} {meal.day:%a %-d} - {_e(title or '-')}{suffix}")

    if plan.rationale:
        lines += ["", _i(plan.rationale)]

    advisories = [v for v in plan.violations if not v.blocking]
    if advisories:
        lines += ["", _b("Worth knowing")]
        lines += [f"\N{WARNING SIGN} {_e(v.message)}" for v in advisories]

    blocking = plan.blocking_violations
    if blocking:
        lines += ["", _b("Unresolved problems")]
        lines += [f"\N{CROSS MARK} {_e(v.message)}" for v in blocking]

    return "\n".join(lines)


def render_attention(concerns: list[Concern], grocery: GroceryList | None) -> str:
    """What to look at before approving - first in the message, or nothing.

    Approving should be one tap when nothing is in doubt, and when something
    is, it should not take opening the full list to find out what.
    """
    lines: list[str] = []
    if concerns:
        lines.append(_b("Before you approve"))
        for c in concerns:
            lines.append(f"\N{WARNING SIGN} {_e(c.message)}")
            if c.ask:
                lines.append(f"    {_i(c.ask)}")
    review = grocery.review_needed if grocery else []
    if review:
        if lines:
            lines.append("")
        lines.append(f"{_b('Check on the list')} ({len(review)})")
        lines += [
            f"  \N{BULLET} {_e(line.name)}" + (f" - {_e(line.note)}" if line.note else "")
            for line in review
        ]
    return "\n".join(lines)


def render_changes(swap_note: str, edits: list[GroceryEdit], grocery: GroceryList | None) -> str:
    """What the human changed while this plan waited - at the top, so the
    assumption behind "we have it" is in front of them when they approve."""
    lines: list[str] = []
    if swap_note:
        lines.append(f"\N{CLOCKWISE RIGHTWARDS AND LEFTWARDS OPEN CIRCLE ARROWS} {_e(swap_note)}")
    if edits:
        if lines:
            lines.append("")
        lines.append(_b("Your changes to the list"))
        lines += [f"  \N{BULLET} {_e(e.describe())}" for e in edits]
    unapplied = grocery.unapplied_edits if grocery else []
    if unapplied:
        lines.append(_i("No longer on the list, so not applied: " + "; ".join(unapplied)))
    return "\n".join(lines)


def render_edits(edits: list[GroceryEdit], orders: list, not_on_list: list[str]) -> str:
    """The edits read back for one tap to confirm."""
    lines = [_b("Change the list?")]
    for edit in edits:
        where = ""
        if edit.action.value == "add" and orders:
            order = orders[min(edit.order or 0, len(orders) - 1)]
            where = f" - order {order.index + 1}, {order.place_on:%a %b %-d}"
        lines.append(f"  \N{BULLET} {_e(edit.describe())}{_e(where)}")
    if not_on_list:
        lines.append(_i("Not on the list: " + ", ".join(not_on_list)))
    return "\n".join(lines)


def render_grocery(grocery: GroceryList) -> str:
    lines = [_b(f"Shopping - week of {grocery.week_start:%b %-d}")]
    for order in grocery.orders:
        lines += [
            "",
            (
                f"{_b(f'Order {order.index + 1}')} - place {order.place_on:%a %b %-d}, "
                f"covers {order.covers_start:%b %-d}-{order.covers_end:%b %-d}"
            ),
        ]
        for category, items in order.by_category().items():
            ordinary = [i for i in items if not i.specialty]
            if not ordinary:
                continue
            lines.append(_i(category.value))
            lines += [f"  \N{BULLET} {_e(line.render())}" for line in ordinary]

    if grocery.specialty:
        lines += ["", f"{_b('Stock up')} - not Whole Foods; keeps for months"]
        lines += [f"  \N{BULLET} {_e(line.render())}" for line in grocery.specialty]

    if grocery.review_needed:
        lines += ["", _b("Check these")]
        lines += [
            f"  \N{WARNING SIGN} {_e(line.name)}" + (f" - {_e(line.note)}" if line.note else "")
            for line in grocery.review_needed
        ]

    if grocery.excluded:
        lines += ["", _i(f"Omitted: {len(grocery.excluded)} items (pantry stock, staples, never-order)")]

    return "\n".join(lines)


def render_ingestion(result) -> str:
    recipe = result.recipe
    lines = [
        _b(recipe.title),
        f"via {_e(result.method)}"
        + (" \N{WARNING SIGN} needs review" if result.needs_review else ""),
        "",
        _e(f"Serves {recipe.servings} | {recipe.total_minutes or '?'} min | {recipe.vessel.value}"),
        "",
        _b("Ingredients"),
    ]
    lines += [f"  \N{BULLET} {_e(i.raw_text)}" for i in recipe.ingredients[:25]]
    if len(recipe.ingredients) > 25:
        lines.append(f"  ... and {len(recipe.ingredients) - 25} more")
    if result.warnings:
        lines += ["", *[f"\N{WARNING SIGN} {_e(w)}" for w in result.warnings]]
    return "\n".join(lines)


def render_similar(similar) -> str:
    """Leads a preview when the library already has something like it."""
    lines = [_b("Already in your library?")]
    lines += [f"\N{WARNING SIGN} {_e(s.title)} ({_e(s.reason)})" for s in similar]
    lines.append(_i("Save anyway only if this is a different dish. If it is a fresh copy of "
                    "one of these, Replace updates that one instead."))
    return "\n".join(lines)


def render_already_saved(title: str) -> str:
    """Leads a preview of a recipe the library already has under this name."""
    return "\n".join([
        _b(f"{title} is already in your library."),
        _i("Replace updates its ingredients, servings, times and source from this copy. "
           "Your title, cuisine, tags, rating, Times Cooked, hands-on time and notes stay."),
    ])


def render_replaced(title: str) -> str:
    return f"Updated {_b(title)} from the new copy."


def render_saved(title: str) -> str:
    return f"Saved {_b(title)}."


def render_item_count(items: int, orders: int) -> str:
    return _i(f"{items} items across {orders} orders.")
