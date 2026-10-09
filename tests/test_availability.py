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


# --- Google adapter, against a fake service ---------------------------------

class FakeGoogle:
    """Just enough of the Calendar v3 service."""

    def __init__(self, calendars: dict[str, str], events_by_id=None):
        self._calendars = calendars
        self._events = events_by_id or {}
        outer = self

        class _CalendarList:
            def list(self, pageToken=None):
                return self

            def execute(self):
                return {"items": [
                    {"id": cid, "summary": name} for name, cid in outer._calendars.items()
                ]}

        class _Events:
            def list(self, calendarId, **kw):
                self._id = calendarId
                return self

            def execute(self):
                return {"items": outer._events.get(self._id, [])}

        self._cl, self._ev = _CalendarList(), _Events()

    def calendarList(self):
        return self._cl

    def events(self):
        return self._ev


def test_calendars_are_resolved_by_display_name():
    from monica.integrations.calendar.google import GoogleCalendar

    service = FakeGoogle({"Kids": "kids@g", "Trips": "trips@g", "Work": "work@g"})
    cal = GoogleCalendar(service, calendar_names=["Kids", "Trips"])
    assert cal.resolve() == {"Kids": "kids@g", "Trips": "trips@g"}


def test_name_matching_ignores_case():
    from monica.integrations.calendar.google import GoogleCalendar

    service = FakeGoogle({"Family Shared Events": "fam@g"})
    cal = GoogleCalendar(service, calendar_names=["family shared events"])
    assert cal.resolve() == {"Family Shared Events": "fam@g"}


def test_an_unknown_calendar_name_raises():
    """A missing calendar is indistinguishable from an empty one otherwise.

    Silently reading nothing from the Trips calendar would look exactly like a
    week with no travel - and that is the week you shop for and then leave.
    """
    from monica.integrations.calendar.google import GoogleCalendar

    service = FakeGoogle({"Kids": "kids@g"})
    cal = GoogleCalendar(service, calendar_names=["Kids", "Trips"])
    with pytest.raises(LookupError) as exc:
        cal.resolve()
    assert "Trips" in str(exc.value)
    assert "Kids" in str(exc.value)


def test_events_are_tagged_with_their_calendar():
    from monica.integrations.calendar.google import GoogleCalendar

    service = FakeGoogle(
        {"Trips": "trips@g"},
        {"trips@g": [{"summary": "Portland",
                      "start": {"date": "2026-11-06"}, "end": {"date": "2026-11-09"}}]},
    )
    cal = GoogleCalendar(service, calendar_names=["Trips"])
    events = cal.events(date(2026, 11, 1), date(2026, 11, 30))
    assert len(events) == 1
    assert events[0].calendar == "Trips"
    assert events[0].all_day
    assert len(events[0].days) == 3  # Google's all-day end is exclusive


def test_free_events_are_returned_but_flagged():
    """Dropping them at the adapter hid every trip.

    TripIt marks everything it syncs as "show as free", including the all-day
    summary that is the only record of a camping weekend. So the adapter keeps
    them and records the flag; the dinner rule is what ignores them.
    """
    from monica.integrations.calendar.google import GoogleCalendar

    service = FakeGoogle(
        {"Kids": "kids@g"},
        {"kids@g": [
            {"summary": "Busy", "start": {"dateTime": "2026-11-03T18:00:00+00:00"},
             "end": {"dateTime": "2026-11-03T19:00:00+00:00"}},
            {"summary": "Pencilled in", "transparency": "transparent",
             "start": {"dateTime": "2026-11-03T18:00:00+00:00"},
             "end": {"dateTime": "2026-11-03T19:00:00+00:00"}},
        ]},
    )
    cal = GoogleCalendar(service, calendar_names=["Kids"])
    events = cal.events(date(2026, 11, 1), date(2026, 11, 30))
    assert {e.title for e in events} == {"Busy", "Pencilled in"}
    assert {e.title: e.shows_as_free for e in events} == {"Busy": False, "Pencilled in": True}


def test_an_event_shown_as_free_does_not_block_dinner():
    monday = WEEK + timedelta(days=1)
    pencilled = timed(monday, 18, 20, title="Maybe drinks")
    pencilled = pencilled.model_copy(update={"shows_as_free": True})
    week = assess_week(WEEK, [pencilled], trip_calendars=TRIPS, dinner_block_minutes=60)
    assert week.blocked_evenings == []


def test_a_trip_summary_shown_as_free_still_counts_as_travel():
    """TripIt marks its trip summaries free; they are still travel."""
    trip = all_day(WEEK + timedelta(days=1), 3, title="Camping in Bodega Bay, CA")
    trip = trip.model_copy(update={"shows_as_free": True})
    week = assess_week(WEEK, [trip], trip_calendars=TRIPS)
    assert len(week.travel_days) == 3
    assert week.skip_week


def test_bookings_inside_a_trip_summary_are_not_a_second_trip():
    """TripIt syncs check-ins and rental cars alongside the trip summary.

    Clustering those as segments would merge a camping weekend with the flight
    that follows it two days later.
    """
    summary = all_day(WEEK + timedelta(days=1), 3, title="Camping in Bodega Bay, CA")
    checkin = timed(WEEK + timedelta(days=1), 21, 22, calendar="Trips", title="Check-in: Sonoma")
    rental = timed(WEEK + timedelta(days=3), 16, 17, calendar="Trips", title="Drop Off Rental Car")
    later_flight = timed(WEEK + timedelta(days=5), 7, 12, calendar="Trips", title="SFO to ORD")

    trips = assess_week(WEEK, [summary, checkin, rental, later_flight],
                        trip_calendars=TRIPS, trip_merge_gap_days=10).trips
    assert len(trips) == 2
    assert trips[0].end == WEEK + timedelta(days=3)
    assert trips[1].start == WEEK + timedelta(days=5)


# --- calibration against a real calendar ------------------------------------

def test_a_short_errand_at_five_does_not_displace_dinner():
    """Daycare pickup is 17:00-17:30 every weekday.

    Counting any overlap at all left two free evenings in an ordinary week,
    which is plainly wrong - a 30-minute pickup is not eating out.
    """
    monday = WEEK + timedelta(days=1)
    pickup = CalendarEvent(
        start=datetime.combine(monday, datetime.min.time()).replace(hour=17),
        end=datetime.combine(monday, datetime.min.time()).replace(hour=17, minute=30),
        title="Daycare pickup",
        calendar="Kids",
    )
    assert pickup.dinner_overlap_minutes(monday) == 30
    week = assess_week(WEEK, [pickup], trip_calendars=TRIPS, dinner_block_minutes=60)
    assert week.blocked_evenings == []


def test_a_real_evening_out_still_blocks():
    wednesday = WEEK + timedelta(days=3)
    show = CalendarEvent(
        start=datetime.combine(wednesday, datetime.min.time()).replace(hour=19),
        end=datetime.combine(wednesday, datetime.min.time()).replace(hour=22),
        title="Reel Rock 20",
        calendar="Family Shared Events",
    )
    assert show.dinner_overlap_minutes(wednesday) == 60
    week = assess_week(WEEK, [show], trip_calendars=TRIPS, dinner_block_minutes=60)
    assert week.blocked_evenings == [wednesday]


def test_routine_titles_never_block_however_long():
    tuesday = WEEK + timedelta(days=2)
    long_pickup = timed(tuesday, 17, 19, calendar="Kids", title="Daycare pickup")
    week = assess_week(
        WEEK, [long_pickup], trip_calendars=TRIPS,
        dinner_block_minutes=60, ignore_patterns=["daycare"],
    )
    assert week.blocked_evenings == []


def test_flight_segments_become_one_trip():
    """TripIt syncs flights, not trips.

    An outbound on Thursday and a return on Sunday is one trip covering the
    days between - read literally it is two one-day trips with the household
    mysteriously home in the middle.
    """
    out = timed(WEEK + timedelta(days=4), 7, 12, calendar="Trips", title="SFO to ORD")
    back = timed(WEEK + timedelta(days=7), 12, 17, calendar="Trips", title="ORD to SFO")
    week = assess_week(WEEK, [out, back], trip_calendars=TRIPS)

    assert len(week.trips) == 1
    assert week.trips[0].start == WEEK + timedelta(days=4)
    assert week.trips[0].end == WEEK + timedelta(days=7)
    assert week.skip_week
    assert "3 days travelling" in week.skip_reason


def test_distant_trips_are_not_merged():
    out = timed(WEEK, 7, 12, calendar="Trips", title="Trip one")
    much_later = timed(WEEK + timedelta(days=40), 7, 12, calendar="Trips", title="Trip two")
    trips = assess_week(WEEK, [out, much_later], trip_calendars=TRIPS,
                        trip_merge_gap_days=10).trips
    assert len(trips) == 2


def test_a_trip_is_invisible_without_looking_past_the_week():
    """The return leg falls outside the planning week.

    Fetching only the week finds the outbound, calls it a one-day trip, and
    plans meals for days nobody is home. This is why the context node reads a
    wider window than it plans for.
    """
    out = timed(WEEK + timedelta(days=4), 7, 12, calendar="Trips", title="SFO to ORD")
    back = timed(WEEK + timedelta(days=7), 12, 17, calendar="Trips", title="ORD to SFO")

    week_only = assess_week(WEEK, [out], trip_calendars=TRIPS)
    assert not week_only.skip_week
    assert len(week_only.travel_days) == 1

    with_return = assess_week(WEEK, [out, back], trip_calendars=TRIPS)
    assert with_return.skip_week


# --- travel without flights -------------------------------------------------

PATTERNS = ["camping", "vacation", "road trip", "out of town"]


def test_camping_marked_on_the_family_calendar_counts_as_travel():
    """TripIt only syncs trips it has bookings for.

    A camping weekend has no flights, so it never reaches the travel calendar -
    the household is away and Monica has no idea. An all-day event saying so on
    any calendar it reads closes that gap.
    """
    trip = all_day(WEEK + timedelta(days=1), 3,
                   calendar="Family Shared Events", title="Camping - Bodega Bay")
    week = assess_week(WEEK, [trip], trip_calendars=TRIPS, trip_patterns=PATTERNS)
    assert len(week.trips) == 1
    assert len(week.travel_days) == 3
    assert week.skip_week


def test_a_timed_event_mentioning_camping_is_not_a_trip():
    """"Book campsite" at 2pm is an errand, not three days away."""
    errand = timed(WEEK + timedelta(days=1), 14, 15,
                   calendar="Family Shared Events", title="Book camping site")
    week = assess_week(WEEK, [errand], trip_calendars=TRIPS, trip_patterns=PATTERNS)
    assert week.trips == []
    assert week.travel_days == []


def test_titles_are_ignored_without_configured_patterns():
    """Matching stays opt-in; without patterns only the travel calendar counts."""
    trip = all_day(WEEK + timedelta(days=1), 3,
                   calendar="Family Shared Events", title="Camping - Bodega Bay")
    week = assess_week(WEEK, [trip], trip_calendars=TRIPS, trip_patterns=[])
    assert week.trips == []


def test_a_marked_trip_does_not_also_block_dinner_as_an_event():
    """It is travel, counted once - not travel plus a dinner-time commitment."""
    trip = all_day(WEEK + timedelta(days=1), 2,
                   calendar="Family Shared Events", title="Camping - Bodega Bay")
    week = assess_week(WEEK, [trip], trip_calendars=TRIPS, trip_patterns=PATTERNS)
    assert week.blocked_evenings == []
    assert len(week.travel_days) == 2


def test_camping_and_flights_merge_into_the_week_verdict():
    camping = all_day(WEEK + timedelta(days=1), 2,
                      calendar="Family Shared Events", title="Camping - Bodega Bay")
    flight = timed(WEEK + timedelta(days=4), 7, 12, calendar="Trips", title="SFO to ORD")
    week = assess_week(WEEK, [camping, flight], trip_calendars=TRIPS,
                       trip_patterns=PATTERNS, trip_merge_gap_days=2)
    assert len(week.travel_days) >= 3
    assert week.skip_week


def test_an_all_day_trip_is_not_swallowed_by_a_nearby_flight():
    """Camping Sun-Tue and a flight on Thursday are two trips, not one.

    Clustering by proximity alone merged them into a single eight-day window,
    which is wrong about the days in between - the household is home.
    """
    camping = all_day(WEEK, 3, calendar="Family Shared Events", title="Camping - Bodega Bay")
    out = timed(WEEK + timedelta(days=4), 7, 12, calendar="Trips", title="SFO to ORD")
    back = timed(WEEK + timedelta(days=7), 12, 17, calendar="Trips", title="ORD to SFO")

    trips = assess_week(WEEK, [camping, out, back], trip_calendars=TRIPS,
                        trip_patterns=PATTERNS, trip_merge_gap_days=10).trips
    assert len(trips) == 2
    assert trips[0].end == WEEK + timedelta(days=2)      # camping ends Tuesday
    assert trips[1].start == WEEK + timedelta(days=4)    # flights start Thursday
