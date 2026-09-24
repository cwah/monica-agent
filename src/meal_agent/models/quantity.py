"""Quantities and unit normalization.

Deliberately not using `pint`. Grocery math needs to be *auditable* more than it
needs to be general: when the list says "buy 2.5 lb shiitake", you want to trace
exactly which recipe lines summed to that. A small explicit registry keeps the
arithmetic readable.

The important honesty here: **count and mass are not interconvertible.** "4 medium
carrots" and "1 lb carrots" cannot be added without a per-item weight. Rather than
invent a density table and silently produce wrong numbers, `Quantity.__add__`
refuses across dimensions and the aggregator keeps the lines separate, flagged for
human reconciliation.
"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Self

from pydantic import BaseModel, Field, model_validator


class Dimension(str, Enum):
    MASS = "mass"
    VOLUME = "volume"
    COUNT = "count"
    #: "to taste", "a big handful" - real in recipes, never added up.
    AMORPHOUS = "amorphous"


class Unit(str, Enum):
    GRAM = "g"
    KILOGRAM = "kg"
    OUNCE = "oz"
    POUND = "lb"

    MILLILITER = "ml"
    LITER = "l"
    TEASPOON = "tsp"
    TABLESPOON = "tbsp"
    CUP = "cup"
    FLUID_OUNCE = "fl_oz"
    PINT = "pint"
    QUART = "quart"

    COUNT = "count"
    BUNCH = "bunch"
    CLOVE = "clove"
    HEAD = "head"
    CAN = "can"
    PACKAGE = "package"
    BAG = "bag"

    TO_TASTE = "to_taste"
    HANDFUL = "handful"

    @property
    def dimension(self) -> Dimension:
        return _UNIT_DIMENSION[self]


_UNIT_DIMENSION: dict[Unit, Dimension] = {
    Unit.GRAM: Dimension.MASS,
    Unit.KILOGRAM: Dimension.MASS,
    Unit.OUNCE: Dimension.MASS,
    Unit.POUND: Dimension.MASS,
    Unit.MILLILITER: Dimension.VOLUME,
    Unit.LITER: Dimension.VOLUME,
    Unit.TEASPOON: Dimension.VOLUME,
    Unit.TABLESPOON: Dimension.VOLUME,
    Unit.CUP: Dimension.VOLUME,
    Unit.FLUID_OUNCE: Dimension.VOLUME,
    Unit.PINT: Dimension.VOLUME,
    Unit.QUART: Dimension.VOLUME,
    Unit.COUNT: Dimension.COUNT,
    Unit.BUNCH: Dimension.COUNT,
    Unit.CLOVE: Dimension.COUNT,
    Unit.HEAD: Dimension.COUNT,
    Unit.CAN: Dimension.COUNT,
    Unit.PACKAGE: Dimension.COUNT,
    Unit.BAG: Dimension.COUNT,
    Unit.TO_TASTE: Dimension.AMORPHOUS,
    Unit.HANDFUL: Dimension.AMORPHOUS,
}

#: Conversion to the canonical unit of each dimension (g, ml, or the count itself).
#: Count-ish units each stay their own species - a "bunch" of cilantro is not
#: interchangeable with a "head" of garlic, so they never share a base.
_TO_BASE: dict[Unit, Decimal] = {
    Unit.GRAM: Decimal(1),
    Unit.KILOGRAM: Decimal(1000),
    Unit.OUNCE: Decimal("28.3495"),
    Unit.POUND: Decimal("453.592"),
    Unit.MILLILITER: Decimal(1),
    Unit.LITER: Decimal(1000),
    Unit.TEASPOON: Decimal("4.92892"),
    Unit.TABLESPOON: Decimal("14.7868"),
    Unit.CUP: Decimal("236.588"),
    Unit.FLUID_OUNCE: Decimal("29.5735"),
    Unit.PINT: Decimal("473.176"),
    Unit.QUART: Decimal("946.353"),
}

_MASS_BASE = Unit.GRAM
_VOLUME_BASE = Unit.MILLILITER


#: Units whose plural is not formed by appending "s".
_IRREGULAR_PLURALS = {"bunch": "bunches"}


def _pluralize(word: str, count: int) -> str:
    if count == 1:
        return word
    return _IRREGULAR_PLURALS.get(word, word + "s")


class IncompatibleUnits(ValueError):
    """Raised when two quantities cannot be combined without extra information."""


class Quantity(BaseModel):
    """An amount of something.

    `amount is None` means the recipe gave no number ("Salt and black pepper",
    "Olive oil"). Such lines still belong on a shopping list as a reminder, but
    they contribute nothing to arithmetic.
    """

    amount: Decimal | None = None
    unit: Unit = Unit.COUNT

    model_config = {"frozen": True}

    @model_validator(mode="after")
    def _check_amorphous(self) -> Self:
        if self.unit.dimension is Dimension.AMORPHOUS and self.amount is not None:
            raise ValueError(f"{self.unit} cannot carry a numeric amount")
        return self

    # -- construction ----------------------------------------------------

    @classmethod
    def of(cls, amount: float | str | Decimal | None, unit: Unit | str) -> "Quantity":
        return cls(
            amount=None if amount is None else Decimal(str(amount)),
            unit=Unit(unit),
        )

    @classmethod
    def unspecified(cls) -> "Quantity":
        return cls(amount=None, unit=Unit.TO_TASTE)

    # -- properties ------------------------------------------------------

    @property
    def dimension(self) -> Dimension:
        return self.unit.dimension

    @property
    def is_measurable(self) -> bool:
        return self.amount is not None and self.dimension is not Dimension.AMORPHOUS

    # -- arithmetic ------------------------------------------------------

    def scaled(self, factor: Decimal | float) -> "Quantity":
        """Multiply, e.g. for a double batch. Unmeasurable amounts pass through."""
        if self.amount is None:
            return self
        return Quantity(amount=self.amount * Decimal(str(factor)), unit=self.unit)

    def to(self, unit: Unit) -> "Quantity":
        """Convert within a dimension. Raises across dimensions."""
        if unit is self.unit:
            return self
        if unit.dimension is not self.dimension:
            raise IncompatibleUnits(f"cannot convert {self.unit} -> {unit}")
        if self.amount is None:
            return Quantity(amount=None, unit=unit)
        if self.dimension is Dimension.COUNT:
            if unit is not self.unit:
                raise IncompatibleUnits(f"count units are not interchangeable: {self.unit} -> {unit}")
            return self
        base = self.amount * _TO_BASE[self.unit]
        return Quantity(amount=base / _TO_BASE[unit], unit=unit)

    def can_add(self, other: "Quantity") -> bool:
        if not (self.is_measurable and other.is_measurable):
            return False
        if self.dimension is not other.dimension:
            return False
        if self.dimension is Dimension.COUNT:
            return self.unit is other.unit
        return True

    def __add__(self, other: "Quantity") -> "Quantity":
        if not self.can_add(other):
            raise IncompatibleUnits(f"cannot add {self!r} and {other!r}")
        if self.dimension is Dimension.COUNT:
            return Quantity(amount=(self.amount or 0) + (other.amount or 0), unit=self.unit)
        target = self.unit
        return Quantity(amount=(self.amount or 0) + other.to(target).amount, unit=target)

    def __sub__(self, other: "Quantity") -> "Quantity":
        if not self.can_add(other):
            raise IncompatibleUnits(f"cannot subtract {other!r} from {self!r}")
        converted = other if self.dimension is Dimension.COUNT else other.to(self.unit)
        remaining = (self.amount or 0) - (converted.amount or 0)
        return Quantity(amount=max(remaining, Decimal(0)), unit=self.unit)

    # -- presentation ----------------------------------------------------

    def humanized(self) -> str:
        """Round into something a shopper can act on.

        Shopping is chunky: you buy 3 lemons, not 2.7. Counts round up, masses
        round to a sensible precision for the magnitude.
        """
        if self.unit is Unit.TO_TASTE:
            return "to taste"
        if self.unit is Unit.HANDFUL:
            return "a handful"
        if self.amount is None:
            return "as needed"

        if self.dimension is Dimension.COUNT:
            rounded = int(self.amount.to_integral_value(rounding="ROUND_CEILING"))
            if self.unit is Unit.COUNT:
                return str(rounded)
            return f"{rounded} {_pluralize(self.unit.value, rounded)}"

        value = self.amount
        if value >= 100:
            text = str(int(value.to_integral_value(rounding="ROUND_HALF_UP")))
        elif value >= 10:
            text = f"{value:.0f}"
        else:
            text = f"{value:.2f}".rstrip("0").rstrip(".")
        return f"{text} {self.unit.value}"

    def __repr__(self) -> str:
        return f"Quantity({self.humanized()})"


def sum_quantities(quantities: list[Quantity]) -> tuple[list[Quantity], list[Quantity]]:
    """Add what can be added; return (combined, unmergeable).

    Groups by dimension, and within COUNT by exact unit. Anything unmeasurable
    ("to taste", "Olive oil") falls into `unmergeable` and is surfaced verbatim
    on the list rather than being dropped.
    """
    buckets: dict[tuple[Dimension, str], Quantity] = {}
    leftovers: list[Quantity] = []

    for q in quantities:
        if not q.is_measurable:
            leftovers.append(q)
            continue
        key = (q.dimension, q.unit.value if q.dimension is Dimension.COUNT else "")
        if key in buckets:
            buckets[key] = buckets[key] + q
        else:
            buckets[key] = q

    return list(buckets.values()), leftovers
