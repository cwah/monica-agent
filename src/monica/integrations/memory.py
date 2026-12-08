"""In-memory adapters satisfying every Protocol in `protocols.py`.

Used by the demo and the test suite. They are the reference implementation of
what each port is supposed to do, and are worth reading before writing the
Notion or Telegram adapter.
"""

from __future__ import annotations

from datetime import date, timedelta

from ..models import (
    BusySlot,
    CalendarEvent,
    GroceryList,
    HouseholdProfile,
    MealPlan,
    PantrySnapshot,
    Quantity,
    Recipe,
)
from ..seed import loader


class InMemoryRecipeRepository:
    def __init__(self, recipes: list[Recipe] | None = None) -> None:
        self._recipes = {r.id: r for r in (recipes if recipes is not None else loader.load_recipes())}
        #: Dish photos set as covers: recipe id -> image bytes.
        self.dish_photos: dict[str, bytes] = {}

    def set_dish_photo(self, recipe_id: str, data: bytes, filename: str, media_type: str) -> bool | None:
        if recipe_id not in self._recipes:
            return None
        self.dish_photos[recipe_id] = bytes(data)
        return True

    def list_recipes(self, *, only_active: bool = True) -> list[Recipe]:
        return list(self._recipes.values())

    def get_recipe(self, recipe_id: str) -> Recipe | None:
        return self._recipes.get(recipe_id)

    def recipe_index(self):
        from ..models import RecipeSummary

        return [
            RecipeSummary(id=r.id, title=r.title, source_url=str(r.source_url) if r.source_url else None,
                          has_cover=bool(r.cover_image_url) or r.id in self.dish_photos)
            for r in self._recipes.values()
        ]

    def record_cook(self, recipe_id: str, *, rating: int | None = None) -> Recipe | None:
        recipe = self._recipes.get(recipe_id)
        if recipe is None:
            return None
        updated = recipe.model_copy(update={
            "times_cooked": recipe.times_cooked + 1,
            "user_rating": rating if rating is not None else recipe.user_rating,
        })
        self._recipes[recipe_id] = updated
        return updated

    def refresh_from_source(self, recipe: Recipe) -> Recipe | None:
        existing = self._recipes.get(recipe.id)
        if existing is None:
            return None
        self._recipes[recipe.id] = existing.refreshed_from(recipe)
        return self._recipes[recipe.id]

    def add_note(self, recipe_id: str, note) -> Recipe | None:
        from .notion.repository import _merge_modifications

        recipe = self._recipes.get(recipe_id)
        if recipe is None:
            return None
        recipe = recipe.model_copy(update={
            "modifications": _merge_modifications(recipe.modifications, [note])
        })
        self._recipes[recipe_id] = recipe
        return recipe

    def upsert_recipe(self, recipe: Recipe) -> Recipe:
        existing = self._recipes.get(recipe.id)
        if existing is not None:
            # Merge household modifications on re-ingest, exactly as the Notion
            # adapter does. Keeping only the existing side here made a notes
            # sync look like a no-op in tests while it wrote notes in production.
            from .notion.repository import _merge_modifications

            recipe = recipe.model_copy(update={
                "modifications": _merge_modifications(existing.modifications, recipe.modifications)
            })
        self._recipes[recipe.id] = recipe
        return recipe


class InMemoryPantryRepository:
    def __init__(self, snapshot: PantrySnapshot | None = None) -> None:
        self._snapshot = snapshot

    def snapshot(self, on: date) -> PantrySnapshot:
        return self._snapshot or loader.load_pantry(on)

    def mark_purchased(self, staple_name: str, on: date) -> None:
        snap = self.snapshot(on)
        for staple in snap.staples:
            if staple.name == staple_name and (
                staple.last_purchased is None or staple.last_purchased < on
            ):
                staple.last_purchased = on
        self._snapshot = snap

    def record_use(self, item_name: str, amount: Quantity, *, week_start: date) -> bool:
        snap = self.snapshot(week_start)
        self._snapshot = snap
        item = snap.item(item_name)
        if item is None or item.used_for_week == week_start or not item.quantity.can_add(amount):
            return False
        item.quantity = item.quantity - amount
        item.used_for_week = week_start
        return True


class InMemoryHouseholdRepository:
    def __init__(self, profile: HouseholdProfile | None = None) -> None:
        self._profile = profile

    def load_profile(self) -> HouseholdProfile:
        return self._profile or loader.load_household()


class InMemoryPlanRepository:
    def __init__(self, plans: list[MealPlan] | None = None) -> None:
        self.plans: list[MealPlan] = list(plans or [])
        self.lists: list[GroceryList] = []
        self.cooked: dict[date, set[str]] = {}

    def save_plan(self, plan: MealPlan) -> MealPlan:
        self.plans = [p for p in self.plans if p.week_start != plan.week_start]
        self.plans.append(plan)
        return plan

    def confirm_cook(self, week_start: date, recipe_id: str) -> None:
        self.cooked.setdefault(week_start, set()).add(recipe_id)

    def cooked_this_week(self, week_start: date) -> list[str]:
        return sorted(self.cooked.get(week_start, set()))

    def recent_cooks(self, before: date, days: int) -> list[tuple[date, str]]:
        earliest = before - timedelta(days=days)
        return [
            (session.day, recipe_id)
            for plan in self.plans
            for session in plan.cook_sessions
            for recipe_id in (session.recipe_id, session.side_recipe_id)
            if recipe_id and earliest <= session.day < before
        ]

    def save_grocery_list(self, grocery: GroceryList) -> GroceryList:
        self.lists.append(grocery)
        return grocery


class StaticCalendar:
    """Calendar stub. Pass busy slots and/or events to exercise the rules."""

    def __init__(
        self,
        slots: list[BusySlot] | None = None,
        events: list[CalendarEvent] | None = None,
    ) -> None:
        self._slots = slots or []
        self._events = events or []

    def busy_slots(self, start: date, end: date) -> list[BusySlot]:
        return [s for s in self._slots if start <= s.start <= end]

    def events(self, start: date, end: date) -> list[CalendarEvent]:
        return [e for e in self._events if e.start.date() <= end and e.end.date() >= start]


class RecordingApprover:
    """Approval port that records instead of messaging."""

    def __init__(self) -> None:
        self.requests: list[tuple[MealPlan, GroceryList]] = []
        self.notifications: list[str] = []

    def request_approval(self, plan: MealPlan, grocery: GroceryList) -> str:
        self.requests.append((plan, grocery))
        return f"approval-{plan.week_start.isoformat()}"

    def notify(self, text: str) -> None:
        self.notifications.append(text)
