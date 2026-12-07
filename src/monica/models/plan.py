"""Meal plans: cook sessions, the nights they cover, and calendar pressure."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from .enums import MealKind, PlanStatus, Severity


class BusySlot(BaseModel):
    """A block of time from Google Calendar that eats into cooking capacity."""

    start: date
    title: str = ""
    minutes: int = 0
    all_day: bool = False


class DayLoad(BaseModel):
    """Derived per-day busyness, used to steer easy recipes onto hard days."""

    day: date
    busy_minutes: int = 0
    event_count: int = 0

    @property
    def is_busy(self) -> bool:
        return self.busy_minutes >= 240 or self.event_count >= 4

    @property
    def is_weekend(self) -> bool:
        from .household import WEEKEND_WEEKDAYS

        return self.day.weekday() in WEEKEND_WEEKDAYS

    def allowance(self, ceiling: int) -> int:
        """Shrink a day's ceiling by how booked it already is.

        The ceiling comes from the household (weeknight vs weekend); this only
        takes time away. A free Saturday keeps its long allowance; a Saturday
        with an all-day commitment does not.
        """
        if self.busy_minutes >= 420:
            return min(ceiling, 15)
        if self.is_busy:
            return min(ceiling, 25)
        return ceiling


class CookSession(BaseModel):
    """One cooking event, producing food for several nights."""

    id: str = Field(default_factory=lambda: uuid4().hex[:8])
    day: date
    recipe_id: str
    scale: Decimal = Decimal(2)
    covers: list[date] = Field(default_factory=list)
    est_active_minutes: int | None = None
    notes: str = ""
    #: A vegetable dish cooked alongside a main that is all protein (pork
    #: chops, a roast chicken). Bought, checked against the rules and eaten
    #: with the main, at the same scale. See `monica.pairing`.
    side_recipe_id: str | None = None

    @model_validator(mode="after")
    def _cook_day_is_covered(self) -> CookSession:
        if self.day not in self.covers:
            self.covers = [self.day, *self.covers]
        return self

    @property
    def leftover_days(self) -> list[date]:
        return [d for d in self.covers if d != self.day]


class PlannedMeal(BaseModel):
    day: date
    kind: MealKind
    recipe_id: str | None = None
    cook_session_id: str | None = None
    note: str = ""


class RuleViolation(BaseModel):
    """A guardrail finding. Hard violations force a replan."""

    rule_id: str
    severity: Severity
    message: str
    recipe_id: str | None = None
    day: date | None = None
    suggestion: str = ""

    @property
    def blocking(self) -> bool:
        return self.severity is Severity.HARD


class MealPlan(BaseModel):
    week_start: date = Field(description="Sunday the week begins")
    cook_sessions: list[CookSession] = Field(default_factory=list)
    meals: list[PlannedMeal] = Field(default_factory=list)

    status: PlanStatus = PlanStatus.DRAFT
    violations: list[RuleViolation] = Field(default_factory=list)
    revision: int = 0
    rationale: str = Field(default="", description="Why the planner chose these recipes")

    notion_page_id: str | None = None

    @property
    def week_days(self) -> list[date]:
        return [self.week_start + timedelta(days=i) for i in range(7)]

    @property
    def recipe_ids(self) -> list[str]:
        """The mains. Sides are `side_ids`; both together are `dish_ids`."""
        return [s.recipe_id for s in self.cook_sessions]

    @property
    def side_ids(self) -> list[str]:
        return [s.side_recipe_id for s in self.cook_sessions if s.side_recipe_id]

    @property
    def dish_ids(self) -> list[str]:
        """Every recipe cooked this week, mains then sides, each once."""
        return list(dict.fromkeys(self.recipe_ids + self.side_ids))

    @property
    def blocking_violations(self) -> list[RuleViolation]:
        return [v for v in self.violations if v.blocking]

    @property
    def is_clean(self) -> bool:
        return not self.blocking_violations

    def session_for(self, day: date) -> CookSession | None:
        for session in self.cook_sessions:
            if day in session.covers:
                return session
        return None

    def uncovered_days(self) -> list[date]:
        covered = {d for s in self.cook_sessions for d in s.covers}
        return [d for d in self.week_days if d not in covered]

    def rebuild_meals(self) -> None:
        """Derive the day-by-day meal list from the cook sessions."""
        meals: list[PlannedMeal] = []
        for day in self.week_days:
            session = self.session_for(day)
            if session is None:
                meals.append(PlannedMeal(day=day, kind=MealKind.FLEX, note="leftovers / out"))
            elif session.day == day:
                meals.append(
                    PlannedMeal(
                        day=day,
                        kind=MealKind.COOK,
                        recipe_id=session.recipe_id,
                        cook_session_id=session.id,
                    )
                )
            else:
                meals.append(
                    PlannedMeal(
                        day=day,
                        kind=MealKind.LEFTOVER,
                        recipe_id=session.recipe_id,
                        cook_session_id=session.id,
                    )
                )
        self.meals = meals
