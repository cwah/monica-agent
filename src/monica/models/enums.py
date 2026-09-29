"""Controlled vocabularies.

Everything the planner reasons about categorically lives here, so that Notion
select-property options and LLM output constraints derive from one source.
"""

from __future__ import annotations

from enum import Enum


class Protein(str, Enum):
    """Primary protein, used for across-the-week variety checks."""

    BEEF = "beef"
    PORK = "pork"
    CHICKEN = "chicken"
    TURKEY = "turkey"
    FISH = "fish"
    SHELLFISH = "shellfish"
    EGG = "egg"
    LEGUME = "legume"
    TOFU = "tofu"
    NONE = "none"


class Cuisine(str, Enum):
    KOREAN = "korean"
    JAPANESE = "japanese"
    CHINESE = "chinese"
    THAI = "thai"
    VIETNAMESE = "vietnamese"
    INDIAN = "indian"
    ASIAN_OTHER = "asian_other"
    MEDITERRANEAN = "mediterranean"
    ITALIAN = "italian"
    MEXICAN = "mexican"
    AMERICAN = "american"
    OTHER = "other"

    @property
    def is_asian(self) -> bool:
        return self in _ASIAN_CUISINES


_ASIAN_CUISINES = frozenset(
    {
        Cuisine.KOREAN,
        Cuisine.JAPANESE,
        Cuisine.CHINESE,
        Cuisine.THAI,
        Cuisine.VIETNAMESE,
        Cuisine.INDIAN,
        Cuisine.ASIAN_OTHER,
    }
)


class Season(str, Enum):
    """Coarse seasonality. A recipe may list several."""

    SPRING = "spring"
    SUMMER = "summer"
    FALL = "fall"
    WINTER = "winter"
    YEAR_ROUND = "year_round"

    @classmethod
    def for_month(cls, month: int) -> "Season":
        if month in (3, 4, 5):
            return cls.SPRING
        if month in (6, 7, 8):
            return cls.SUMMER
        if month in (9, 10, 11):
            return cls.FALL
        return cls.WINTER


class Vessel(str, Enum):
    """How many things you have to wash. Drives the 'one pan' preference."""

    SHEET_PAN = "sheet_pan"
    ONE_POT = "one_pot"
    SKILLET = "skillet"
    NO_COOK = "no_cook"
    AIR_FRYER = "air_fryer"
    MULTI = "multi"

    @property
    def is_single_vessel(self) -> bool:
        return self is not Vessel.MULTI


class ReheatQuality(str, Enum):
    """How well a dish survives to the next day.

    Central to this household: every cook is a double batch eaten across two
    nights, so a recipe that reheats poorly is structurally risky even if the
    cook night itself is excellent.
    """

    IMPROVES = "improves"
    GOOD = "good"
    ACCEPTABLE = "acceptable"
    POOR = "poor"

    @property
    def suitable_for_leftovers(self) -> bool:
        return self in (ReheatQuality.IMPROVES, ReheatQuality.GOOD, ReheatQuality.ACCEPTABLE)


class MealKind(str, Enum):
    COOK = "cook"
    LEFTOVER = "leftover"
    FLEX = "flex"


class GroceryCategory(str, Enum):
    """Store sections; also the grouping used in the rendered list."""

    PRODUCE = "produce"
    MEAT = "meat"
    SEAFOOD = "seafood"
    DAIRY = "dairy"
    DAIRY_ALTERNATIVE = "dairy_alternative"
    FROZEN = "frozen"
    BAKERY = "bakery"
    PANTRY = "pantry"
    BEVERAGE = "beverage"
    BABY = "baby"
    HOUSEHOLD = "household"
    PREPARED = "prepared"


class StorageLocation(str, Enum):
    FRIDGE = "fridge"
    FREEZER = "freezer"
    PANTRY = "pantry"
    COUNTER = "counter"


class SourceType(str, Enum):
    WEB = "web"
    IMAGE = "image"
    MANUAL = "manual"


class RuleKind(str, Enum):
    EXCLUDE = "exclude"
    LIMIT_CADENCE = "limit_cadence"
    PREFER = "prefer"
    REQUIRE = "require"


class Severity(str, Enum):
    HARD = "hard"
    SOFT = "soft"


class PlanStatus(str, Enum):
    DRAFT = "draft"
    GUARDRAIL_FAILED = "guardrail_failed"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
