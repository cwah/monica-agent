"""After dinner: did the planned meal happen, and how did it go?

Planned and cooked are different facts (see `PlanRepository.confirm_cook`), and
`scripts/log_cook.py` only gets run when someone remembers to. So on a cook
night the bot asks once, in the evening, and a tap records it. The note that
follows lands on that recipe without anyone typing its title.

Kept free of Telegram, so every decision here is testable with plain fakes.
Leftover nights are not asked about: it is the same dish, and a second prompt
for it is noise.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .graph.state import recipe_lookup
from .models import HouseholdModification, MealKind


@dataclass(frozen=True)
class Cook:
    day: date
    week: date
    recipe_id: str
    title: str
    #: Position among that day's cooks, for the callback key. Almost always 0.
    index: int = 0

    @property
    def key(self) -> str:
        """Short enough for Telegram's 64-byte callback data, and enough to find
        the cook again from the plan after a restart."""
        return f"{self.day.isoformat()}:{self.index}"


def week_of(day: date) -> date:
    """The Sunday on or before `day` - weeks start on Sunday."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def cooks_on(orchestrator, day: date) -> list[Cook]:
    """The cooks planned for `day` in that week's approved plan.

    An unapproved plan has not been shopped for, so nothing in it is asked about.
    """
    week = week_of(day)
    snapshot = orchestrator.state(week)
    values = getattr(snapshot, "values", None) or {}
    plan = values.get("plan")
    if plan is None or values.get("status") != "approved":
        return []
    titles = {r.id: r.title for r in recipe_lookup(values).values()}
    meals = [
        m for m in plan.meals
        if m.day == day and m.kind is MealKind.COOK and m.recipe_id
    ]
    return [
        Cook(day, week, m.recipe_id, titles.get(m.recipe_id, m.recipe_id), index=i)
        for i, m in enumerate(meals)
    ]


def find_cook(orchestrator, key: str) -> Cook | None:
    day, _, index = key.partition(":")
    try:
        cooks = cooks_on(orchestrator, date.fromisoformat(day))
        return cooks[int(index or 0)]
    except (ValueError, IndexError):
        return None


@dataclass(frozen=True)
class Made:
    times_cooked: int | None
    already: bool = False
    #: Why the week's plan page was not marked, if it was not. The count still
    #: went up, so this is worth saying but not worth failing over.
    week_problem: str = ""


def record_made(recipes, plans, cook: Cook) -> Made:
    """Count the cook once, and mark it on the week's plan.

    Asking twice - a double tap, or the prompt sent again after a restart -
    must not count it twice, so a cook already marked on the plan is left alone.
    """
    if plans is not None and cook.recipe_id in plans.cooked_this_week(cook.week):
        recipe = recipes.get_recipe(cook.recipe_id)
        return Made(recipe.times_cooked if recipe else None, already=True)

    updated = recipes.record_cook(cook.recipe_id)
    if updated is None:
        raise LookupError(f"{cook.title} is no longer in the recipe library")
    problem = ""
    if plans is not None:
        try:
            plans.confirm_cook(cook.week, cook.recipe_id)
        except LookupError as exc:
            problem = str(exc)
    return Made(updated.times_cooked, week_problem=problem)


def save_note(recipes, recipe_id: str, text: str, today: date):
    """Add a household note. Returns the recipe, or None if it is gone."""
    note = HouseholdModification(note=text.strip(), recorded_at=today, source="telegram")
    return recipes.add_note(recipe_id, note)


#: More matches than this and buttons stop being quicker than typing more.
MAX_MATCHES = 8


def match_recipes(library, query: str) -> list:
    """Recipes whose title holds every word of `query`, case-insensitively.

    Words rather than a substring, so "pepper beef" finds "Black Pepper Beef
    and Cabbage Stir-Fry". An exact title wins outright.
    """
    words = query.lower().split()
    if not words:
        return []
    found = [r for r in library if all(w in r.title.lower() for w in words)]
    exact = [r for r in found if r.title.lower() == query.strip().lower()]
    return exact or sorted(found, key=lambda r: r.title.lower())
