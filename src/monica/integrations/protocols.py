"""Ports for every external system.

The graph depends on these Protocols, never on `notion_client` or
`googleapiclient` directly. Two payoffs:

- The whole planning graph runs in tests against in-memory fakes, no network.
- Swapping Notion for something else is a new adapter, not a graph rewrite.

Adapters live in `integrations/notion`, `integrations/calendar`,
`integrations/telegram`.
"""

from __future__ import annotations

from datetime import date
from typing import Protocol, runtime_checkable

from ..models import (
    BusySlot,
    CalendarEvent,
    GroceryList,
    HouseholdModification,
    HouseholdProfile,
    MealPlan,
    PantrySnapshot,
    Quantity,
    Recipe,
    RecipeSummary,
)


@runtime_checkable
class RecipeRepository(Protocol):
    """Recipe storage. Backed by a Notion database in production."""

    def list_recipes(self, *, only_active: bool = True) -> list[Recipe]: ...

    def get_recipe(self, recipe_id: str) -> Recipe | None: ...

    def recipe_index(self) -> list[RecipeSummary]:
        """Every recipe's id, title and source link, active or not. One cheap
        read, for finding a recipe by name and spotting duplicates."""
        ...

    def upsert_recipe(self, recipe: Recipe) -> Recipe:
        """Create or update. Must preserve the Household Modifications block."""
        ...

    def refresh_from_source(self, recipe: Recipe) -> Recipe | None:
        """Re-import over a saved recipe: write only `SOURCE_FIELDS`, replacing
        the ingredient list, and leave everything the household set alone.
        Returns the merged recipe, or None if it is not in the library.
        """
        ...

    def record_cook(self, recipe_id: str, *, rating: int | None = None) -> Recipe | None:
        """Increment times_cooked, optionally set the household's rating.

        times_cooked is only meaningful if something maintains it. Imported from
        NYT it is a one-off snapshot of "has been cooked at least once"; this is
        what turns it into a count.
        """
        ...

    def add_note(self, recipe_id: str, note: HouseholdModification) -> Recipe | None:
        """Add one household note, merged with the existing ones.

        Writes the notes and nothing else. `upsert_recipe` rewrites every
        property from the copy it is given, so a note saved from a copy read
        before a cook was logged would quietly put Times Cooked back.
        Returns None if the recipe does not exist.
        """
        ...


@runtime_checkable
class PantryRepository(Protocol):
    def snapshot(self, on: date) -> PantrySnapshot: ...

    def mark_purchased(self, staple_name: str, on: date) -> None:
        """Advance a staple's cadence clock after an order is placed.

        Never moves it backwards: replanning an old week must not make a staple
        look overdue.
        """
        ...

    def record_use(self, item_name: str, amount: Quantity, *, week_start: date) -> bool:
        """Subtract stock a plan will use. Returns whether anything changed.

        Idempotent per week - approving the same week twice draws once.
        """
        ...


@runtime_checkable
class HouseholdRepository(Protocol):
    def load_profile(self) -> HouseholdProfile: ...


@runtime_checkable
class PlanRepository(Protocol):
    def save_plan(self, plan: MealPlan) -> MealPlan: ...

    def save_grocery_list(self, grocery: GroceryList) -> GroceryList: ...

    def confirm_cook(self, week_start: date, recipe_id: str) -> None:
        """Mark a planned recipe as actually cooked.

        Planned and cooked are different facts. The recency penalty and cadence
        rules read plans, which is the right signal for "don't propose this
        again next week", but only a human can say a meal actually happened.
        """
        ...

    def cooked_this_week(self, week_start: date) -> list[str]:
        """Recipe ids confirmed cooked in that week."""
        ...

    def recent_cooks(self, before: date, days: int) -> list[tuple[date, str]]:
        """(cook_date, recipe_id) for the `days` before `before`.

        Needed by two things that were silently inert without it: the recency
        penalty that stops the planner proposing the same week forever, and the
        cadence rules, whose window extends past the week being planned.
        """
        ...


@runtime_checkable
class CalendarPort(Protocol):
    def busy_slots(self, start: date, end: date) -> list[BusySlot]:
        """Coarse busyness, for steering quick recipes onto loaded days."""
        ...

    def events(self, start: date, end: date) -> list[CalendarEvent]:
        """Individual events, tagged with the calendar they came from.

        Needed because the rules care about *which* calendar: a trip is a trip
        because it is on the travel calendar, not because of its title.
        """
        ...


@runtime_checkable
class ApprovalPort(Protocol):
    """Human-in-the-loop gate.

    `request_approval` must be non-blocking: it pushes a message with inline
    keyboard buttons and returns. The graph interrupts, and the bot's callback
    handler resumes it with the decision.
    """

    def request_approval(self, plan: MealPlan, grocery: GroceryList) -> str:
        """Send the approval prompt; return a correlation token."""
        ...

    def notify(self, text: str) -> None: ...


@runtime_checkable
class LLMPort(Protocol):
    """Used for planning rationale, recipe parsing fallback, and vision."""

    def complete(self, system: str, user: str, *, json_schema: dict | None = None) -> str: ...

    def vision(self, system: str, user: str, image_bytes: bytes, media_type: str) -> str: ...
