"""Pantry state and recurring-staple cadence.

Two distinct concepts, easy to conflate:

- `PantryItem` - something believed to be in the house right now. Subtracted from
  the grocery list.
- `StapleRule` - something bought on a rhythm regardless of recipes (yogurt,
  eggs, granola). Added to the grocery list when due.

The cadences in the seed data were derived from real Whole Foods order history,
so `StapleRule.is_due` is doing empirical work, not guessing.
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field

from .enums import GroceryCategory, StorageLocation
from .quantity import Quantity


class PantryItem(BaseModel):
    name: str
    quantity: Quantity = Field(default_factory=Quantity.unspecified)
    category: GroceryCategory = GroceryCategory.PANTRY
    location: StorageLocation = StorageLocation.PANTRY

    expires_on: date | None = None
    #: When a human last confirmed the quantity. Monica's own bookkeeping never
    #: sets it, so a figure that has only been decremented since reads as
    #: unchecked - which it is.
    verified_on: date | None = None
    #: The week whose planned use was last subtracted. Approving the same week
    #: twice must not draw the stock down twice.
    used_for_week: date | None = None
    #: Assumed always present (salt, soy sauce). Never added to a list unless
    #: explicitly flagged empty.
    is_staple: bool = False
    notion_page_id: str | None = None

    @property
    def key(self) -> str:
        return self.name.strip().lower()

    def is_expired(self, on: date) -> bool:
        return self.expires_on is not None and self.expires_on < on

    def is_unverified(self, on: date, max_age_days: int) -> bool:
        return self.verified_on is None or (on - self.verified_on).days > max_age_days


class StapleRule(BaseModel):
    """A recurring purchase with an observed cadence."""

    name: str
    #: Exact product string to search for at the store.
    product: str
    category: GroceryCategory = GroceryCategory.PANTRY
    cadence_days: int = 7
    quantity_per_purchase: Quantity = Field(default_factory=lambda: Quantity.of(1, "count"))
    last_purchased: date | None = None
    enabled: bool = True
    notes: str = ""

    def is_due(self, on: date) -> bool:
        if not self.enabled:
            return False
        if self.last_purchased is None:
            return True
        return (on - self.last_purchased).days >= self.cadence_days

    def days_overdue(self, on: date) -> int:
        if self.last_purchased is None:
            return 0
        return max(0, (on - self.last_purchased).days - self.cadence_days)

    def is_stale(self, on: date) -> bool:
        """No purchase recorded for over two cycles.

        Either the record is wrong or the household stopped buying it, and
        both are for a human to say - re-adding it every week on the strength
        of a date months old is how a list fills up with things nobody wants.
        """
        return self.last_purchased is None or self.days_overdue(on) >= self.cadence_days


class PantrySnapshot(BaseModel):
    """What we believe is in the house at `captured_at`."""

    captured_at: date
    items: list[PantryItem] = Field(default_factory=list)
    staples: list[StapleRule] = Field(default_factory=list)

    def _index(self) -> dict[str, PantryItem]:
        return {item.key: item for item in self.items}

    def item(self, ingredient_key: str) -> PantryItem | None:
        return self._index().get(ingredient_key.strip().lower())

    def available(self, ingredient_key: str, on: date | None = None) -> Quantity | None:
        """How much of `ingredient_key` is on hand, ignoring expired stock."""
        item = self._index().get(ingredient_key.strip().lower())
        if item is None:
            return None
        if on and item.is_expired(on):
            return None
        return item.quantity

    def is_assumed_staple(self, ingredient_key: str) -> bool:
        item = self._index().get(ingredient_key.strip().lower())
        return bool(item and item.is_staple)

    def due_staples(self, on: date) -> list[StapleRule]:
        return [s for s in self.staples if s.is_due(on)]
