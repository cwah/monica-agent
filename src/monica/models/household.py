"""Household profile: who eats, what they won't eat, and how the week is shaped.

This is the configuration object the whole graph reads from. It is loaded once
from Notion (or the YAML seed) and threaded through every node.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from .enums import Cuisine, Protein, RuleKind, Severity

#: Saturday and Sunday. date.weekday() is Mon=0 .. Sun=6.
WEEKEND_WEEKDAYS = frozenset({5, 6})


def _is_weekend(day: date) -> bool:
    return day.weekday() in WEEKEND_WEEKDAYS


class DietaryRule(BaseModel):
    """A constraint the guardrail node enforces.

    `hard` rules block a plan. `soft` rules produce advisory findings that ride
    along to the human approval step but do not force a revision.
    """

    id: str
    kind: RuleKind
    severity: Severity = Severity.HARD
    rationale: str = ""

    #: Ingredient-name substrings that trigger this rule.
    ingredient_patterns: list[str] = Field(default_factory=list)
    #: Proteins this rule applies to.
    proteins: list[Protein] = Field(default_factory=list)

    #: For LIMIT_CADENCE: at most `max_occurrences` cook sessions per `window_days`.
    max_occurrences: int | None = None
    window_days: int | None = None

    #: When set, the rule is satisfied if an acceptable substitute exists.
    allows_substitution: bool = False
    accepted_substitutes: list[str] = Field(default_factory=list)


class InfantProfile(BaseModel):
    name: str | None = None
    feeding_style: Literal["purees", "baby_led_weaning", "combination"] = "combination"
    #: Allergens already introduced without reaction - safe to include.
    introduced_allergens: list[str] = Field(default_factory=list)
    notes: str = ""


class StoreProfile(BaseModel):
    name: str = "Whole Foods Market"
    location: str = "Potrero Hill"
    address: str = ""
    fulfillment: Literal["pickup", "delivery"] = "pickup"
    #: Weekday numbers (Mon=0) on which an order may be placed.
    order_weekdays: list[int] = Field(default_factory=lambda: [6, 2])
    #: How many days of food a single order must cover.
    order_covers_days: int = 4

    #: Calendars to read, by their display name in Google Calendar.
    calendars: list[str] = Field(default_factory=list)
    #: Of those, the ones whose events mean "away from home". TripIt has no
    #: usable API, so trips arrive as all-day events on a synced calendar and
    #: the calendar name is the only reliable signal.
    trip_calendars: list[str] = Field(default_factory=list)

    def next_order_dates(self, week_start: date, count: int = 2) -> list[date]:
        """The order dates falling in the planning week, in chronological order."""
        found: list[date] = []
        for offset in range(14):
            day = week_start + timedelta(days=offset)
            if day.weekday() in self.order_weekdays:
                found.append(day)
            if len(found) == count:
                break
        return found


class HouseholdProfile(BaseModel):
    adults: int = 2
    infants: list[InfantProfile] = Field(default_factory=list)

    # -- cooking rhythm --------------------------------------------------
    cooks_per_week: int = 3
    #: Each cook covers the cook night plus this many leftover nights.
    leftover_nights_per_cook: int = 1
    #: Default batch multiplier applied to every recipe.
    default_batch_scale: Decimal = Decimal(2)

    # -- preferences -----------------------------------------------------
    preferred_cuisines: list[Cuisine] = Field(default_factory=list)
    #: The effort a dish should ideally take on any day. Dishes at or under
    #: this are rewarded; it is a preference, not a ceiling.
    max_effort_minutes: int = 30
    #: Hard ceilings by kind of day. A long braise is a fine Saturday project
    #: and a bad Tuesday, so the limit depends on which evening it lands on.
    weeknight_effort_limit: int = 45
    weekend_effort_limit: int = 120
    prefer_single_vessel: bool = True
    require_complete_meal: bool = Field(
        default=True, description="Protein + vegetable + carbohydrate in one dish"
    )

    # -- quality floor for agent-proposed recipes -------------------------
    min_source_stars: Decimal = Decimal("4.5")
    min_source_reviews: int = 100

    #: Minutes of the 5-8pm window an event must consume before it counts as
    #: displacing dinner. A short errand does not stop you cooking.
    dinner_block_minutes: int = 60
    #: Events whose titles match these are routine and never block dinner,
    #: however long they run.
    ignore_event_patterns: list[str] = Field(default_factory=list)
    #: Flight segments arrive separately; events on a travel calendar closer
    #: together than this are one trip, so the days between them count as away.
    trip_merge_gap_days: int = 10
    #: Titles that mean "away" on ANY calendar read, not just the travel one.
    #: TripIt only syncs trips it has bookings for, so camping, road trips and
    #: driving to family never reach the travel calendar at all. Matching is
    #: restricted to all-day events, so "book campsite" at 2pm is not a trip.
    trip_event_patterns: list[str] = Field(default_factory=list)

    #: Pantry stock not confirmed by a human for longer than this is still
    #: subtracted from the list, but flagged: buying something twice is cheap,
    #: discovering the freezer is empty at 6pm is not.
    pantry_verify_days: int = 14

    dietary_rules: list[DietaryRule] = Field(default_factory=list)
    store: StoreProfile = Field(default_factory=StoreProfile)

    #: Items never ordered, whatever a recipe says (e.g. bread from a bakery).
    never_order: list[str] = Field(default_factory=list)

    def effort_limit_for(self, day: date) -> int:
        """The longest cook this day can absorb, before calendar load."""
        return self.weekend_effort_limit if _is_weekend(day) else self.weeknight_effort_limit

    @property
    def dinners_per_week(self) -> int:
        return self.cooks_per_week * (1 + self.leftover_nights_per_cook)

    @property
    def flex_nights(self) -> int:
        return max(0, 7 - self.dinners_per_week)

    @property
    def has_infant(self) -> bool:
        return bool(self.infants)

    def hard_rules(self) -> list[DietaryRule]:
        return [r for r in self.dietary_rules if r.severity is Severity.HARD]

    def cadence_rules(self) -> list[DietaryRule]:
        return [r for r in self.dietary_rules if r.kind is RuleKind.LIMIT_CADENCE]
