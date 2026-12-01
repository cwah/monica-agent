"""Grocery lines, split into the store's order windows."""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field

from .enums import GroceryCategory
from .quantity import Quantity


class GroceryLine(BaseModel):
    """One thing to buy, with full provenance.

    `needed_for` and `source_lines` exist so any number on the list can be traced
    back to the recipe lines that produced it. Without that, a wrong quantity is
    undebuggable.
    """

    name: str
    quantity: Quantity
    category: GroceryCategory = GroceryCategory.PANTRY

    needed_for: list[str] = Field(default_factory=list, description="Recipe titles")
    source_lines: list[str] = Field(default_factory=list, description="Raw ingredient text")

    #: Amount already in the pantry that was subtracted.
    pantry_covered: Quantity | None = None
    #: True when this line comes from a staple cadence rather than a recipe.
    from_staple_rule: bool = False
    #: Exact product string for the store search, when known.
    product_hint: str | None = None
    #: Shelf-stable item a Whole Foods may not carry - an Asian grocery or
    #: online order. Listed separately because it keeps for months, so it is a
    #: stock-up decision rather than part of the weekly shop.
    specialty: bool = False

    note: str = ""
    #: Set when quantities could not be merged and a human should reconcile.
    needs_review: bool = False

    def render(self) -> str:
        qty = self.quantity.humanized()
        base = f"{qty} {self.name}" if qty not in ("as needed", "to taste") else self.name
        if self.note:
            base += f" ({self.note})"
        return base


class PantryDraw(BaseModel):
    """Stock the list relies on being in the house - and will use up.

    Recorded so that approving the plan can draw the pantry down. Without it the
    same 2 lb of chicken in the freezer covers every week forever.
    """

    name: str
    quantity: Quantity


class OrderWindow(BaseModel):
    """One shop, covering a contiguous run of days."""

    index: int
    place_on: date
    covers_start: date
    covers_end: date
    lines: list[GroceryLine] = Field(default_factory=list)

    @property
    def days_covered(self) -> int:
        return (self.covers_end - self.covers_start).days + 1

    def by_category(self) -> dict[GroceryCategory, list[GroceryLine]]:
        grouped: dict[GroceryCategory, list[GroceryLine]] = {}
        for line in self.lines:
            grouped.setdefault(line.category, []).append(line)
        return dict(sorted(grouped.items(), key=lambda kv: kv[0].value))


class GroceryList(BaseModel):
    week_start: date
    orders: list[OrderWindow] = Field(default_factory=list)
    excluded: list[str] = Field(
        default_factory=list, description="Deliberately omitted, with reason"
    )
    pantry_draws: list[PantryDraw] = Field(default_factory=list)

    @property
    def all_lines(self) -> list[GroceryLine]:
        return [line for order in self.orders for line in order.lines]

    @property
    def review_needed(self) -> list[GroceryLine]:
        return [line for line in self.all_lines if line.needs_review]

    @property
    def specialty(self) -> list[GroceryLine]:
        """Stock-up items, not part of the weekly supermarket run."""
        return [line for line in self.all_lines if line.specialty]

    @property
    def supermarket(self) -> list[GroceryLine]:
        return [line for line in self.all_lines if not line.specialty]
