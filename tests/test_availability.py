"""Calendar rules: when to skip a week, and which evenings are free."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from monica.models.calendar import CalendarEvent, WeekAvailability
from monica.rules.availability import assess_week, shopping_weekend

WEEK = date(2026, 11, 1)  # a Sunday
TRIPS = {"Trips"}


def timed(day: date, start_hour: int, end_hour: int, *, calendar="Family Shared Events", title=""):
    return CalendarEvent(
        start=datetime.combine(day, datetime.min.time()).replace(hour=start_hour),
        end=datetime.combine(day, datetime.min.time()).replace(hour=end_hour),
        title=title,
        calendar=calendar,
    )


def all_day(first: date, nights: int, *, calendar="Trips", title="Trip"):
    """Google's all-day end is exclusive, which this mirrors."""
    return CalendarEvent(
        start=datetime.combine(first, datetime.min.time()),
        end=datetime.combine(first + timedelta(days=nights), datetime.min.time()),
        title=title,
        calendar=calendar,
        all_day=True,
    )


# --- dinner-time events -----------------------------------------------------

def test_an_event_over_dinner_blocks_that_evening():
    tuesday = WEEK + timedelta(days=2)
    week = assess_week(WEEK, [timed(tuesday, 18, 19, title="School concert")], trip_calendars=TRIPS)
    assert week.blocked_evenings == [tuesday]
    assert tuesday not in week.available_days


def test_an_event_that_ends_before_dinner_does_not_block():
    tuesday = WEEK + timedelta(days=2)
    week = assess_week(WEEK, [timed(tuesday, 15, 17)], trip_calendars=TRIPS)
    assert week.blocked_evenings == []


def test_an_event_that_starts_after_dinner_does_not_block():
    tuesday = WEEK + timedelta(days=2)
    week = assess_week(WEEK, [timed(tuesday, 20, 22)], trip_calendars=TRIPS)
    assert week.blocked_evenings == []


def test_an_event_straddling_the_window_blocks():
    tuesday = WEEK + timedelta(days=2)
    week = assess_week(WEEK, [timed(tuesday, 16, 21)], trip_calendars=TRIPS)
    assert week.blocked_evenings == [tuesday]


def test_an_all_day_event_does_not_block_dinner():
    """A birthday or a deadline marked all-day does not stop you cooking."""
    tuesday = WEEK + timedelta(days=2)
    event = all_day(tuesday, 1, calendar="Family Shared Events", title="Report due")
    week = assess_week(WEEK, [event], trip_calendars=TRIPS)
    assert week.blocked_evenings == []
    assert week.travel_days == []


# --- trips ------------------------------------------------------------------

def test_a_trip_over_the_shopping_weekend_skips_the_week():
    """The week starts on shopping day; away for it and the fridge is empty."""
    trip = all_day(WEEK - timedelta(days=2), 4, title="Portland")
    week = assess_week(WEEK, [trip], trip_calendars=TRIPS)
    assert week.skip_week
    assert "shopping weekend" in week.skip_reason
    assert "Portland" in week.skip_reason


def test_the_shopping_weekend_is_the_saturday_and_the_sunday():
    assert shopping_weekend(WEEK) == [WEEK - timedelta(days=1), WEEK]


def test_three_travel_days_midweek_skips_the_week():
    trip = all_day(WEEK + timedelta(days=2), 3, title="Conference")
    week = assess_week(WEEK, [trip], trip_calendars=TRIPS)
    assert week.skip_week
    assert "3 days travelling" in week.skip_reason


def test_two_travel_days_midweek_does_not_skip_the_week():
    trip = all_day(WEEK + timedelta(days=2), 2, title="Overnight")
    week = assess_week(WEEK, [trip], trip_calendars=TRIPS)
    assert not week.skip_week
    assert len(week.travel_days) == 2
    assert len(week.available_days) == 5


def test_a_trip_is_identified_by_its_calendar_not_its_title():
    """TripIt titles are free text; the calendar it syncs to is the signal."""
    looks_like_a_trip = all_day(WEEK + timedelta(days=2), 3,
                                calendar="Family Shared Events", title="Flight to Tokyo")
    week = assess_week(WEEK, [looks_like_a_trip], trip_calendars=TRIPS)
    assert not week.skip_week
    assert week.travel_days == []


def test_a_trip_outside_the_week_is_ignored():
    trip = all_day(WEEK + timedelta(days=14), 5, title="Later trip")
    week = assess_week(WEEK, [trip], trip_calendars=TRIPS)
    assert not week.skip_week
    assert week.travel_days == []


# --- how many cooks fit -----------------------------------------------------

def test_cooks_supported_counts_evenings_not_days():
    """A cook feeds its own night plus the leftover nights after it."""
    week = WeekAvailability(week_start=WEEK)
    assert week.cooks_supported(leftover_nights=1) == 3  # 7 free evenings

    busy = WeekAvailability(
        week_start=WEEK,
        blocked_evenings=[WEEK + timedelta(days=i) for i in (1, 2, 3)],
    )
    assert len(busy.available_days) == 4
    assert busy.cooks_supported(leftover_nights=1) == 2


def test_a_week_with_one_free_evening_supports_no_double_batch():
    week = WeekAvailability(
        week_start=WEEK,
        blocked_evenings=[WEEK + timedelta(days=i) for i in range(1, 7)],
    )
    assert week.cooks_supported(leftover_nights=1) == 0


# --- through the planning graph ---------------------------------------------

def orchestrator(events):
    from monica.graph.orchestrator import Orchestrator
    from monica.integrations.memory import (
        InMemoryHouseholdRepository,
        InMemoryPantryRepository,
        InMemoryPlanRepository,
        InMemoryRecipeRepository,
        RecordingApprover,
        StaticCalendar,
    )

    return Orchestrator(
        households=InMemoryHouseholdRepository(),
        recipes=InMemoryRecipeRepository(),
        pantry=InMemoryPantryRepository(),
        calendar=StaticCalendar(events=events),
        approver=RecordingApprover(),
        plans=InMemoryPlanRepository(),
    )


def test_a_travel_week_produces_no_cooks_at_all():
    trip = all_day(WEEK - timedelta(days=2), 4, title="Portland")
    state = orchestrator([trip]).plan_week(WEEK)
    plan = state["plan"]
    assert plan.cook_sessions == []
    assert "No plan this week" in plan.rationale
    assert "Portland" in plan.rationale


def test_a_normal_week_still_gets_the_usual_cooks():
    state = orchestrator([]).plan_week(WEEK)
    assert len(state["plan"].cook_sessions) == 3


def test_cooking_is_never_scheduled_on_a_booked_evening():
    blocked = [WEEK + timedelta(days=i) for i in (1, 3)]
    events = [timed(d, 18, 20, title="Dinner out") for d in blocked]
    state = orchestrator(events).plan_week(WEEK)
    cook_days = {s.day for s in state["plan"].cook_sessions}
    assert cook_days.isdisjoint(blocked)


def test_leftovers_are_not_counted_on_a_booked_evening():
    """A cook on Monday does not cover Tuesday if Tuesday is spoken for."""
    tuesday = WEEK + timedelta(days=2)
    state = orchestrator([timed(tuesday, 18, 20, title="Out")]).plan_week(WEEK)
    for session in state["plan"].cook_sessions:
        assert tuesday not in session.covers


def test_a_busy_week_plans_fewer_cooks():
    """Four free evenings carry two double batches, not three."""
    blocked = [WEEK + timedelta(days=i) for i in (1, 2, 4)]
    events = [timed(d, 18, 20) for d in blocked]
    state = orchestrator(events).plan_week(WEEK)
    assert len(state["plan"].cook_sessions) == 2


def test_the_trace_explains_what_the_calendar_did():
    trip = all_day(WEEK + timedelta(days=2), 2, title="Overnight")
    state = orchestrator([trip, timed(WEEK + timedelta(days=5), 18, 20)]).plan_week(WEEK)
    context = next(e for e in state["trace"] if e.node == "context_retriever")
    joined = " ".join(context.detail["calendar"])
    assert "Overnight" in joined
    assert "booked over dinner" in joined
