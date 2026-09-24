"""Unit arithmetic - the part most likely to silently produce wrong shopping."""

from decimal import Decimal

import pytest

from meal_agent.models import Dimension, IncompatibleUnits, Quantity, Unit, sum_quantities


def test_mass_converts_and_adds():
    total = Quantity.of(1, Unit.POUND) + Quantity.of(8, Unit.OUNCE)
    assert total.unit is Unit.POUND
    assert round(total.amount, 2) == Decimal("1.50")


def test_count_units_are_distinct_species():
    """A clove of garlic is not a head of garlic. Refusing to add is the point."""
    with pytest.raises(IncompatibleUnits):
        Quantity.of(6, Unit.CLOVE) + Quantity.of(3, Unit.HEAD)


def test_count_and_mass_never_combine():
    with pytest.raises(IncompatibleUnits):
        Quantity.of(4, Unit.COUNT) + Quantity.of(1, Unit.POUND)


def test_unmeasurable_quantities_survive_but_do_not_sum():
    combined, leftovers = sum_quantities(
        [Quantity.of(2, Unit.TABLESPOON), Quantity.unspecified(), Quantity.of(1, Unit.TABLESPOON)]
    )
    assert len(combined) == 1
    assert combined[0].amount == Decimal(3)
    assert len(leftovers) == 1  # the "to taste" line is not lost


def test_sum_keeps_incompatible_dimensions_apart():
    combined, _ = sum_quantities(
        [Quantity.of(6, Unit.CLOVE), Quantity.of(3, Unit.HEAD), Quantity.of(2, Unit.CLOVE)]
    )
    assert len(combined) == 2  # cloves merged, heads separate


def test_scaling_for_double_batch():
    assert Quantity.of("1.5", Unit.POUND).scaled(2).amount == Decimal("3.0")


def test_subtract_floors_at_zero():
    remaining = Quantity.of(1, Unit.POUND) - Quantity.of(2, Unit.POUND)
    assert remaining.amount == Decimal(0)


def test_counts_round_up_because_shopping_is_chunky():
    assert Quantity.of("2.1", Unit.COUNT).humanized() == "3"


def test_irregular_plural():
    assert Quantity.of(2, Unit.BUNCH).humanized() == "2 bunches"
    assert Quantity.of(1, Unit.BUNCH).humanized() == "1 bunch"
