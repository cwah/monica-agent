"""Meal Planner node.

Selection is **deterministic and scored**, not delegated to an LLM. The reason is
inspectability: when the plan puts japchae on Sunday you can read the scoring
breakdown and see exactly which terms drove it. An LLM is used only to write the
human-facing rationale prose *after* the choice is made, where a hallucination is
cosmetic rather than structural.

Algorithm:
1. Choose cook days - spread across the week, preferring low-calendar-load days.
2. Score every candidate recipe for each cook day.
3. Greedily assign the best (day, recipe) pair, then re-score; each pick changes
   the scores of the rest via the variety penalties.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from ...ingredients import infer_proteins, season_friction
from ...integrations.protocols import LLMPort
from ...models import (
    CookSession,
    Cuisine,
    DayLoad,
    GroceryCategory,
    HouseholdProfile,
    MealPlan,
    PlanStatus,
    Protein,
    Recipe,
    ReheatQuality,
    Season,
)
from ...pairing import cuisines_go_together, needs_vegetable_side
from ..state import PlanningState, TraceEvent, recipe_lookup
from .grocery import PERISHABLE_CATEGORIES


@dataclass
class ScoreCard:
    """Every term that contributed, kept for the trace."""

    recipe_id: str
    day: date
    terms: dict[str, float] = field(default_factory=dict)

    @property
    def total(self) -> float:
        return sum(self.terms.values())

    def explain(self) -> str:
        parts = [f"{k}{v:+.1f}" for k, v in sorted(self.terms.items(), key=lambda kv: -abs(kv[1]))]
        return f"{self.total:+.1f} (" + ", ".join(parts) + ")"


# Weights are module-level so they are trivially tunable and visible.
W_CUISINE_PREFERRED = 3.0
W_SINGLE_VESSEL = 2.0
W_WITHIN_TIME_BUDGET = 2.5
#: Past what this evening can absorb. Large enough that a long braise does not
#: land on a Tuesday while any alternative exists, without being a hard gate -
#: the guardrail catches it if scoring somehow lets one through.
W_OVER_DAY_LIMIT = -9.0
#: A weekend day that can take a longer cook should attract one, otherwise the
#: long recipes simply never get made.
W_WEEKEND_PROJECT = 2.0
W_BUSY_DAY_QUICK = 3.0
# Reheat quality is a mild preference, not a gate. The household wants roughly
# one dish a week that keeps; requiring all three ruled out every fish recipe.
W_REHEAT_IMPROVES = 1.5
W_REHEAT_POOR = -1.0
#: Applied once per week to the first cook that keeps well, so a plan tends to
#: contain one without every dish having to.
W_WEEKLY_KEEPER = 2.5
#: Scales with ingredient-level seasonal friction (0-1), so a dish with one
#: awkward ingredient is nudged, not banned.
W_SEASON_FRICTION = -4.0
W_PROTEIN_REPEAT = -5.0
W_CUISINE_REPEAT = -1.5
W_USER_RATING = 1.0
W_RECENTLY_COOKED = -2.0
W_COMPLETE_MEAL = 1.5
#: Choosing a vegetable side for a protein-only main. Same cuisine first - a
#: tomato and egg stir-fry beside steamed fish, not a tamarind salad.
W_SIDE_SAME_CUISINE = 3.0
W_SIDE_PREFERRED_CUISINE = 1.0
#: Cooked within the last few weeks. Without this the planner proposes the same
#: week forever whenever the eligible pool is small - which it usually is.
W_COOKED_RECENTLY = -7.0
#: Every distinct thing to buy that nothing chosen so far already needs. Small
#: per item - a dish is not worse for having a long list - but it adds up, and
#: it is what makes the planner prefer a week that buys fewer things.
W_NEW_INGREDIENT = -0.25
#: An ingredient another dish this week already buys. Perishables count for
#: more: the second use of a bunch of cilantro is the half that would otherwise
#: be thrown out. Capped, so overlap cannot outvote everything else.
W_SHARED_PERISHABLE = 0.75
W_SHARED_OTHER = 0.25
SHARED_CAP = 3.0
#: Across weeks: the share of recent cooks that already had this protein,
#: scaled. Three weeks of chicken makes chicken expensive; one chicken dinner
#: in three barely registers. The within-week repeat is `W_PROTEIN_REPEAT`.
W_PROTEIN_RECENT_WEEKS = -6.0
PROTEIN_WINDOW_DAYS = 21
RECENCY_DECAY_DAYS = 28


@dataclass
class WeekContext:
    """What scoring needs to know beyond the recipe and the day.

    `ignore` holds ingredient keys that never reach the shopping list - assumed
    staples - and `never` the never-order list, so neither counts as a new
    purchase or a shared one: sharing salt is not reuse. `recent_proteins` is
    each protein's share of the cooks in the last `PROTEIN_WINDOW_DAYS`.
    """

    ignore: set[str] = field(default_factory=set)
    never: set[str] = field(default_factory=set)
    recent_proteins: dict[Protein, float] = field(default_factory=dict)

    def to_buy(self, recipe: Recipe) -> dict[str, GroceryCategory]:
        """Ingredient keys this dish would put on the list, with their category."""
        keys: dict[str, GroceryCategory] = {}
        for ingredient in recipe.ingredients:
            key = ingredient.key
            if ingredient.assumed_staple or key in self.ignore:
                continue
            if any(term in key for term in self.never):
                continue
            keys[key] = ingredient.category
        return keys


def week_context(state: PlanningState) -> WeekContext:
    """Built once per planner pass. History ids resolve through the recipes in
    state; one no longer there simply does not count."""
    household: HouseholdProfile = state["household"]
    pantry = state.get("pantry")
    ignore = {i.name.strip().lower() for i in pantry.items if i.is_staple} if pantry else set()

    lookup = recipe_lookup(state)
    start = state["week_start"]
    window = [
        lookup[rid] for when, rid in state.get("cook_history", [])
        if rid in lookup and 0 < (start - when).days <= PROTEIN_WINDOW_DAYS
        and has_protein(lookup[rid])
    ]
    shares: dict[Protein, float] = {}
    for recipe in window:
        for protein in set(recipe.proteins) - {Protein.NONE}:
            shares[protein] = shares.get(protein, 0.0) + 1 / len(window)
    return WeekContext(
        ignore=ignore, never={n.lower() for n in household.never_order}, recent_proteins=shares
    )


def _recency_penalty(recipe: Recipe, day: date, history: list[tuple[date, str]]) -> float:
    """Linear decay from the most recent cook of this recipe.

    Cooked yesterday is a strong negative; a month ago is none. Only the most
    recent occurrence counts - cooking something twice last month should not
    bury it forever.
    """
    days = [(day - when).days for when, rid in history if rid == recipe.id and when <= day]
    if not days:
        return 0.0
    freshest = min(days)
    if freshest >= RECENCY_DECAY_DAYS:
        return 0.0
    return W_COOKED_RECENTLY * (1 - freshest / RECENCY_DECAY_DAYS)


def _score(
    recipe: Recipe,
    day: date,
    load: DayLoad,
    household: HouseholdProfile,
    already_chosen: list[Recipe],
    history: list[tuple[date, str]] | None = None,
    week: WeekContext | None = None,
) -> ScoreCard:
    card = ScoreCard(recipe_id=recipe.id, day=day)
    week = week or WeekContext()

    if recipe.cuisine in household.preferred_cuisines:
        card.terms["preferred_cuisine"] = W_CUISINE_PREFERRED

    if household.prefer_single_vessel and recipe.vessel.is_single_vessel:
        card.terms["single_vessel"] = W_SINGLE_VESSEL

    effort = recipe.effort_minutes
    allowance = load.allowance(household.effort_limit_for(day))
    if effort > allowance:
        card.terms["over_day_limit"] = W_OVER_DAY_LIMIT
    elif effort <= household.max_effort_minutes:
        card.terms["within_time_budget"] = W_WITHIN_TIME_BUDGET

    # Put the long dishes where there is room for them.
    if load.is_weekend and effort > household.max_effort_minutes and effort <= allowance:
        card.terms["weekend_project"] = W_WEEKEND_PROJECT

    # A busy evening strongly favours the quickest options.
    if load.is_busy and effort <= 25:
        card.terms["quick_on_busy_day"] = W_BUSY_DAY_QUICK

    if recipe.reheat_quality is ReheatQuality.IMPROVES:
        card.terms["reheats_well"] = W_REHEAT_IMPROVES
    elif recipe.reheat_quality is ReheatQuality.POOR:
        card.terms["reheats_poorly"] = W_REHEAT_POOR

    # Reward the first keeper of the week, not every keeper.
    if recipe.reheat_quality.suitable_for_leftovers and not any(
        r.reheat_quality.suitable_for_leftovers for r in already_chosen
    ):
        card.terms["weekly_keeper"] = W_WEEKLY_KEEPER

    friction, _ = season_friction(recipe, Season.for_month(day.month))
    if friction:
        card.terms["out_of_season"] = W_SEASON_FRICTION * friction

    # Variety: penalise proteins and cuisines already used this week.
    chosen_proteins = {p for r in already_chosen for p in r.proteins if p is not Protein.NONE}
    overlap = chosen_proteins.intersection(recipe.proteins)
    if overlap:
        card.terms["protein_repeat"] = W_PROTEIN_REPEAT * len(overlap)

    if any(r.cuisine is recipe.cuisine for r in already_chosen):
        card.terms["cuisine_repeat"] = W_CUISINE_REPEAT

    # Across weeks: the protein the last few weeks leaned on.
    recent = max((week.recent_proteins.get(p, 0.0) for p in recipe.proteins), default=0.0)
    if recent:
        card.terms["protein_recent_weeks"] = W_PROTEIN_RECENT_WEEKS * recent

    # Fewer things to buy, and each used more than once.
    buying: set[str] = set()
    for other in already_chosen:
        buying.update(week.to_buy(other))
    mine = week.to_buy(recipe)
    new = [k for k in mine if k not in buying]
    if new:
        card.terms["to_buy"] = W_NEW_INGREDIENT * len(new)
    shared = sum(
        W_SHARED_PERISHABLE if category in PERISHABLE_CATEGORIES else W_SHARED_OTHER
        for key, category in mine.items() if key in buying
    )
    if shared:
        card.terms["shared_ingredients"] = min(shared, SHARED_CAP)

    # The published average discriminates; the household's own stars do not,
    # because everything they keep is a 5. Fall back to their rating only when
    # a recipe has no public one.
    average = recipe.source_rating.stars
    if average is not None:
        card.terms["avg_rating"] = W_USER_RATING * float(average - Decimal("4.5"))
    elif recipe.user_rating:
        card.terms["user_rating"] = W_USER_RATING * (recipe.user_rating - 3)

    if household.require_complete_meal and _is_complete_meal(recipe):
        card.terms["complete_meal"] = W_COMPLETE_MEAL

    penalty = _recency_penalty(recipe, day, history or [])
    if penalty:
        card.terms["cooked_recently"] = penalty

    return card


def _score_side(
    side: Recipe,
    main: Recipe,
    day: date,
    household: HouseholdProfile,
    history: list[tuple[date, str]],
) -> ScoreCard:
    card = ScoreCard(recipe_id=side.id, day=day)
    if side.cuisine is main.cuisine and side.cuisine is not Cuisine.OTHER:
        card.terms["same_cuisine"] = W_SIDE_SAME_CUISINE
    elif side.cuisine in household.preferred_cuisines:
        card.terms["preferred_cuisine"] = W_SIDE_PREFERRED_CUISINE
    friction, _ = season_friction(side, Season.for_month(day.month))
    if friction:
        card.terms["out_of_season"] = W_SEASON_FRICTION * friction
    # Cooked with the main, so it is eaten on the leftover nights too.
    if side.reheat_quality is ReheatQuality.POOR:
        card.terms["reheats_poorly"] = W_REHEAT_POOR
    if side.user_rating is not None:
        card.terms["user_rating"] = W_USER_RATING * (side.user_rating - 3)
    penalty = _recency_penalty(side, day, history)
    if penalty:
        card.terms["cooked_recently"] = penalty
    return card


def _choose_side(
    main: Recipe,
    day: date,
    sides: list[Recipe],
    household: HouseholdProfile,
    taken: set[str],
    history: list[tuple[date, str]],
) -> tuple[Recipe | None, str]:
    """The vegetable dish to cook beside `main`, and a line for the trace.

    Only for a main that is all protein, and only a side that fits the
    evening's effort limit with the main - two dishes on a weeknight is the
    cost, so it must still be a weeknight's cooking. Nothing that fits means
    the main is planned alone; the side is a preference, never a gate.
    """
    if not needs_vegetable_side(main):
        return None, ""
    budget = household.effort_limit_for(day) - main.effort_minutes
    pool = [
        s for s in sides
        if s.id not in taken and s.id != main.id and s.effort_minutes <= budget
        and cuisines_go_together(main.cuisine, s.cuisine)
    ]
    if not pool:
        return None, f"   no vegetable side goes with {main.title} in the {budget} min left"
    cards = [_score_side(s, main, day, household, history) for s in pool]
    best = min(range(len(pool)), key=lambda i: _rank(cards[i], pool[i]))
    return pool[best], f"   + side {pool[best].title}: {cards[best].explain()}"


class _ServeWith:
    """Adapter so an accompaniment string can be read by infer_proteins.

    A vegetarian pasta served with leftover chicken is a complete dinner; the
    protein just is not in the recipe's own ingredient list.
    """

    def __init__(self, text: str) -> None:
        self.name = text
        self.raw_text = text


def _rank(card: ScoreCard, recipe: Recipe) -> tuple:
    """Total ordering over candidates. Lower sorts first.

    Score alone is not a total order - ties are common, and `max()` would then
    resolve them by whatever order the repository happened to return, so the
    same library planned from YAML and from Notion could produce different
    weeks. Ties break toward the quicker cook, then by id so the outcome is
    reproducible regardless of source.
    """
    return (-card.total, recipe.effort_minutes, recipe.id)


def has_protein(recipe: Recipe) -> bool:
    """Whether a protein is present, in the dish or served alongside it.

    This is the eligibility bar - a dinner needs a protein. Being a *complete*
    meal (protein, vegetable and a starch together) is a preference scored
    later: salmon with corn and tomatoes is a perfectly good dinner that simply
    has no starch in the pan.
    """
    if any(p is not Protein.NONE for p in recipe.proteins):
        return True
    accompaniments = " ".join(recipe.serve_with).lower()
    return bool(accompaniments and infer_proteins([_ServeWith(accompaniments)]))


def _is_complete_meal(recipe: Recipe) -> bool:
    """Protein + vegetable + carbohydrate, counting what it is served with.

    "In one dish" was too strict: a chicken salad with bread alongside is
    dinner, and refusing to count the bread made a perfectly good main look like
    lunch. A recipe can satisfy this three ways - tag itself `complete_meal`,
    carry a carbohydrate in its own ingredients, or name one in `serve_with`.
    """
    if "complete_meal" in recipe.tags:
        return True

    if not has_protein(recipe):
        return False

    accompaniments = " ".join(recipe.serve_with).lower()
    names = " ".join(i.key for i in recipe.ingredients) + " " + accompaniments
    return any(
        token in names
        for token in (
            "rice", "noodle", "potato", "pasta", "gnocchi", "bean", "chickpea",
            "tortilla", "bread", "pita", "bun", "roll", "couscous", "barley",
            "quinoa", "polenta", "farro",
        )
    )


def _choose_cook_days(
    week_start: date,
    loads: list[DayLoad],
    count: int,
    available: set[date] | None = None,
) -> list[date]:
    """Spread cooks across the week, preferring quieter days.

    Cooking every other day is the natural fit for cook-then-leftovers, so we
    start from an even spread and nudge each slot toward the least busy of its
    neighbours. Evenings the calendar has already claimed are not candidates at
    all - cooking for a night nobody is home is food thrown away.
    """
    if count <= 0:
        return []
    by_day = {load.day: load for load in loads}
    week = [week_start + timedelta(days=i) for i in range(7)]
    usable = [d for d in week if available is None or d in available]
    if not usable:
        return []

    stride = max(1, 7 // count)
    chosen: list[date] = []

    for i in range(count):
        ideal = week_start + timedelta(days=i * stride)
        # Widen outward from the ideal day until a free evening turns up.
        window = [ideal + timedelta(days=d) for d in (0, 1, -1, 2, -2, 3, -3)]
        window = [d for d in window if d in usable and d not in chosen]
        if not window:
            continue
        chosen.append(min(window, key=lambda d: by_day[d].busy_minutes if d in by_day else 0))

    return sorted(chosen)


def build_planner_node(llm: LLMPort | None = None):
    def meal_planner(state: PlanningState) -> dict:
        household: HouseholdProfile = state["household"]
        availability = state.get("availability")
        if availability is not None and availability.skip_week:
            plan = MealPlan(
                week_start=state["week_start"],
                status=PlanStatus.DRAFT,
                rationale=f"No plan this week - {availability.skip_reason}.",
            )
            plan.rebuild_meals()
            return {
                "plan": plan,
                "trace": [
                    TraceEvent(
                        node="meal_planner",
                        summary=f"skipped: {availability.skip_reason}",
                        detail={"trips": [t.title for t in availability.trips]},
                    )
                ],
            }

        swap = state.get("swap_request")
        current: MealPlan | None = state.get("plan")
        if swap is not None and current is not None and current.cook_sessions:
            return _swap(state, swap, current, llm)

        candidates: list[Recipe] = list(state.get("candidate_recipes", []))
        loads: list[DayLoad] = state.get("day_loads", [])
        excluded = set(state.get("excluded_recipe_ids", []))
        candidates = [r for r in candidates if r.id not in excluded]
        sides: list[Recipe] = [r for r in state.get("side_recipes", []) if r.id not in excluded]
        history: list = list(state.get("cook_history", []))

        availability = state.get("availability")
        free = set(availability.available_days) if availability else None
        wanted = household.cooks_per_week
        if availability:
            # Never plan more cooks than the free evenings can carry.
            wanted = min(wanted, availability.cooks_supported(household.leftover_nights_per_cook))
        cook_days = _choose_cook_days(state["week_start"], loads, wanted, free)
        load_by_day = {load.day: load for load in loads}
        week = week_context(state)

        chosen: list[Recipe] = []
        sessions: list[CookSession] = []
        scorecards: list[str] = []

        for day in cook_days:
            load = load_by_day.get(day, DayLoad(day=day))
            taken = {c.id for c in chosen} | {s.side_recipe_id for s in sessions if s.side_recipe_id}
            pool = [r for r in candidates if r.id not in taken]
            if not pool:
                break

            cards = [_score(r, day, load, household, chosen, history, week) for r in pool]
            best_index = min(range(len(cards)), key=lambda i: _rank(cards[i], pool[i]))
            best_recipe, best_card = pool[best_index], cards[best_index]

            covers = [day] + [
                day + timedelta(days=n + 1) for n in range(household.leftover_nights_per_cook)
            ]
            covers = [d for d in covers if d <= state["week_start"] + timedelta(days=6)]
            # Leftovers eaten on a night nobody is home are leftovers binned.
            if free is not None:
                covers = [d for d in covers if d in free]

            side, side_line = _choose_side(
                best_recipe, day, sides, household, taken | {best_recipe.id}, history
            )
            sessions.append(
                CookSession(
                    day=day,
                    recipe_id=best_recipe.id,
                    scale=household.default_batch_scale,
                    covers=covers,
                    est_active_minutes=best_recipe.effort_minutes
                    + (side.effort_minutes if side else 0),
                    side_recipe_id=side.id if side else None,
                )
            )
            chosen.append(best_recipe)
            scorecards.append(f"{day.isoformat()} -> {best_recipe.title}: {best_card.explain()}")
            if side_line:
                scorecards.append(side_line)

        plan = MealPlan(
            week_start=state["week_start"],
            cook_sessions=sessions,
            status=PlanStatus.DRAFT,
            revision=state.get("revision", 0),
        )
        plan.rebuild_meals()
        plan.rationale = _rationale(plan, chosen, llm)

        return {
            "plan": plan,
            "trace": [
                TraceEvent(
                    node="meal_planner",
                    summary=f"selected {len(sessions)} cooks from {len(candidates)} candidates",
                    detail={"scores": scorecards},
                )
            ],
        }

    return meal_planner


#: Score terms in words, for saying why Monica chose to swap a cook.
_TERM_WORDS = {
    "over_day_limit": "too long for that evening",
    "protein_repeat": "repeats a protein from this week",
    "protein_recent_weeks": "a protein the last few weeks leaned on",
    "cuisine_repeat": "repeats a cuisine",
    "cooked_recently": "cooked recently",
    "out_of_season": "out of season",
    "reheats_poorly": "reheats poorly",
    "to_buy": "a long shopping list of its own",
}


def _swap(state: PlanningState, swap, current: MealPlan, llm: LLMPort | None) -> dict:
    """Replace one cook, keeping the rest of the week exactly as it was.

    The replacement is scored with the rest of the week as already chosen, so
    it is the dish that best fits *this* week - shares its herbs, avoids its
    proteins - rather than the best dish in the abstract. When the human did
    not say which cook, the one that scores worst against the rest goes.
    """
    from ..state import SwapRequest

    household: HouseholdProfile = state["household"]
    lookup = recipe_lookup(state)
    excluded = set(state.get("excluded_recipe_ids", []))
    history = list(state.get("cook_history", []))
    week = week_context(state)
    load_by_day = {load.day: load for load in state.get("day_loads", [])}

    def others_than(target: CookSession) -> list[Recipe]:
        return [lookup[s.recipe_id] for s in current.cook_sessions
                if s is not target and s.recipe_id in lookup]

    def fit(session: CookSession) -> ScoreCard:
        recipe = lookup[session.recipe_id]
        load = load_by_day.get(session.day, DayLoad(day=session.day))
        return _score(recipe, session.day, load, household, others_than(session), history, week)

    why = ""
    if swap.day is not None:
        target = current.session_for(swap.day)
        if target is None:
            return _swap_result(state, current, swap, f"Nothing is cooked for {swap.day:%A}, so nothing was swapped.")
    else:
        scored = [(fit(s), s) for s in current.cook_sessions if s.recipe_id in lookup]
        if not scored:
            return _swap_result(state, current, swap, "Could not find a cook to swap.")
        card, target = min(scored, key=lambda cs: (cs[0].total, cs[1].day))
        worst = sorted((v, k) for k, v in card.terms.items() if v < 0)[:2]
        reasons = [_TERM_WORDS.get(k, k.replace("_", " ")) for _, k in worst]
        why = " - it fit the week worst" + (f" ({', '.join(reasons)})" if reasons else "")

    old = lookup.get(target.recipe_id)
    old_title = old.title if old else target.recipe_id
    load = load_by_day.get(target.day, DayLoad(day=target.day))
    others = others_than(target)
    taken = {s.recipe_id for s in current.cook_sessions} | {
        s.side_recipe_id for s in current.cook_sessions if s.side_recipe_id
    }
    candidates = [r for r in state.get("candidate_recipes", []) if r.id not in excluded]

    note = ""
    wanted = swap.recipe_id
    if wanted is not None and wanted in excluded:
        named = lookup[wanted].title if wanted in lookup else wanted
        note = f" {named} broke a rule for that day, so Monica chose instead."
        wanted = None
    if wanted is not None and wanted == target.recipe_id:
        return _swap_result(state, current, swap, f"{old_title} is already {target.day:%A}'s dinner.")
    if wanted is not None:
        pool = [r for r in candidates if r.id == wanted]
        if not pool:
            return _swap_result(
                state, current, swap,
                f"{wanted} cannot be planned this week, so {old_title} stays.",
            )
    else:
        pool = [r for r in candidates if r.id not in taken]
    if not pool:
        return _swap_result(state, current, swap, f"Nothing else fits {target.day:%A}, so {old_title} stays.")

    cards = [_score(r, target.day, load, household, others, history, week) for r in pool]
    best = min(range(len(pool)), key=lambda i: _rank(cards[i], pool[i]))
    new, new_card = pool[best], cards[best]

    sides = [r for r in state.get("side_recipes", []) if r.id not in excluded]
    side, side_line = _choose_side(
        new, target.day, sides, household, (taken - {target.recipe_id, target.side_recipe_id}) | {new.id}, history
    )
    replaced = target.model_copy(update={
        "recipe_id": new.id,
        "side_recipe_id": side.id if side else None,
        "est_active_minutes": new.effort_minutes + (side.effort_minutes if side else 0),
    })
    plan = current.model_copy(deep=True, update={
        "cook_sessions": [replaced if s is target else s for s in current.cook_sessions],
        "status": PlanStatus.DRAFT,
        "revision": state.get("revision", 0),
        "violations": [],
    })
    plan.rebuild_meals()
    plan.rationale = _rationale(plan, [*others, new], llm)

    summary = f"Swapped {target.day:%A}: {old_title} for {new.title}{why}.{note}"
    lines = [f"{target.day.isoformat()} -> {new.title}: {new_card.explain()}"]
    if side_line:
        lines.append(side_line)
    return {
        "plan": plan,
        # Pin the day: a guardrail retry must swap the same cook again, not
        # pick whichever now looks worst.
        "swap_request": SwapRequest(day=target.day, recipe_id=wanted),
        "swap_note": summary,
        "excluded_recipe_ids": sorted(excluded | {target.recipe_id}),
        "trace": [TraceEvent(node="meal_planner", summary=summary, detail={"scores": lines})],
    }


def _swap_result(state: PlanningState, plan: MealPlan, swap, note: str) -> dict:
    """A swap that changed nothing still says why."""
    return {
        "plan": plan,
        "swap_note": note,
        "trace": [TraceEvent(node="meal_planner", summary=note)],
    }


def _rationale(plan: MealPlan, chosen: list[Recipe], llm: LLMPort | None) -> str:
    """Prose explanation. Falls back to a deterministic summary without an LLM."""
    proteins = sorted({p.value for r in chosen for p in r.proteins if p is not Protein.NONE})
    cuisines = sorted({r.cuisine.value for r in chosen})
    summary = (
        f"{len(chosen)} cooks covering {len([m for m in plan.meals if m.kind.value != 'flex'])} "
        f"dinners. Proteins: {', '.join(proteins) or 'none'}. Cuisines: {', '.join(cuisines)}."
    )
    if llm is None:
        return summary

    try:
        return llm.complete(
            system=(
                "You explain a week's meal plan to the person who will cook it. "
                "Two or three sentences. Concrete, no filler, no adjectives like "
                "'delicious'. Name the tradeoff you made."
            ),
            user="\n".join([summary, *[r.prompt_context() for r in chosen]]),
        )
    except Exception:  # noqa: BLE001 - rationale is cosmetic; never fail the run
        return summary
