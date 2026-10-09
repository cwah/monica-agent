"""Turn calendar events into a verdict on the week.

The two rules the household asked for, kept here rather than in the calendar
adapter so they can be read and changed without touching Google's API:

1. **Skip the week entirely** when a trip covers the weekend the shop happens
   on, or when three or more days that week are spent away. Either way most of
   the food would go uneaten.
2. **Drop individual evenings** that already have something between 5 and 8pm.

Rule 1 is about the week being a write-off; rule 2 is about trimming it.
"""

from __future__ import annotations

from datetime import date, timedelta

from ..models.calendar import CalendarEvent, TripWindow, WeekAvailability

#: Away this many days in the week and there is not enough left to cook for.
TRAVEL_DAYS_THAT_WRITE_OFF_A_WEEK = 3

#: How far either side of the week to read events when looking for trips.
#: A trip that starts on Thursday and returns the following Sunday is invisible
#: if you only fetch the planning week - you see the outbound flight, call it a
#: one-day trip, and plan meals for the days in between when nobody is home.
TRIP_LOOKAROUND_DAYS = 21


def looks_like_travel(event: CalendarEvent, patterns: list[str]) -> bool:
    """An all-day event whose title says the household is away.

    Needed because the travel calendar only knows about trips with bookings:
    TripIt syncs flights, so camping and road trips never appear. Restricted to
    all-day events on purpose - "book campsite" at 2pm is an errand.
    """
    if not event.all_day or not patterns:
        return False
    lowered = (event.title or "").lower()
    return any(pattern.lower() in lowered for pattern in patterns)


def trips_from_events(
    events: list[CalendarEvent],
    trip_calendars: set[str],
    *,
    merge_gap_days: int = 10,
    trip_patterns: list[str] | None = None,
) -> list[TripWindow]:
    """Group travel-calendar events into the trips they describe.

    TripIt syncs *flight segments*, not trips: an outbound on the 15th and a
    return on the 18th, with nothing in between. Taken literally that is two
    one-day trips and the household is home on the 16th and 17th - which is
    exactly backwards, and the days in the middle are the ones that matter.

    So events on a travel calendar that sit closer together than the merge gap
    are treated as one trip spanning the whole period. Two genuinely separate
    trips within the gap would merge, which errs toward not planning food for
    a week nobody is home.
    """
    # TripIt publishes a trip-level all-day event alongside the bookings:
    # "Camping in Bodega Bay, CA" spanning Oct 11-13. That is authoritative and
    # needs no inference. The individual bookings - flights, check-ins, rental
    # cars - are only used to reconstruct a trip the summary did not cover.
    whole_trips: list[TripWindow] = []
    segments: list[tuple[date, date, str]] = []

    for event in events:
        on_travel_calendar = event.calendar in trip_calendars
        marked = looks_like_travel(event, trip_patterns or [])
        if not on_travel_calendar and not marked:
            continue
        days = event.days
        if not days:
            continue
        if event.all_day:
            whole_trips.append(TripWindow(start=days[0], end=days[-1], title=event.title))
        else:
            segments.append((days[0], days[-1], event.title))

    # Bookings inside a trip the summary already describes add nothing, and
    # clustering them across two nearby trips would wrongly join them.
    segments = [
        seg for seg in segments
        if not any(trip.covers(seg[0]) or trip.covers(seg[1]) for trip in whole_trips)
    ]

    if not segments:
        return sorted(whole_trips, key=lambda t: t.start)

    # Cluster the timed segments: an outbound and its return are one trip.
    # Clustering only within this group keeps a camping weekend from being
    # swallowed by a flight two days later.
    segments.sort()
    clustered: list[TripWindow] = []
    start, end, title = segments[0]
    for next_start, next_end, next_title in segments[1:]:
        if (next_start - end).days <= merge_gap_days:
            end = max(end, next_end)
            if next_title and next_title != title:
                title = f"{title} / {next_title}"
        else:
            clustered.append(TripWindow(start=start, end=end, title=title))
            start, end, title = next_start, next_end, next_title
    clustered.append(TripWindow(start=start, end=end, title=title))

    return sorted(whole_trips + clustered, key=lambda t: t.start)


def shopping_weekend(week_start: date) -> list[date]:
    """The Saturday and Sunday the week's first shop depends on.

    The planning week begins on Sunday, which is also shopping day, so the
    weekend that matters is the Saturday before plus that Sunday. Away for
    either and the week starts with an empty fridge.
    """
    return [week_start - timedelta(days=1), week_start]


def is_routine(title: str, patterns: list[str]) -> bool:
    """Recurring logistics that never displace dinner."""
    lowered = (title or "").lower()
    return any(pattern.lower() in lowered for pattern in patterns)


def assess_week(
    week_start: date,
    events: list[CalendarEvent],
    *,
    trip_calendars: set[str] | None = None,
    dinner_block_minutes: int = 60,
    ignore_patterns: list[str] | None = None,
    trip_merge_gap_days: int = 10,
    trip_patterns: list[str] | None = None,
) -> WeekAvailability:
    week_days = [week_start + timedelta(days=i) for i in range(7)]
    last_day = week_days[-1]
    ignore_patterns = ignore_patterns or []

    trips = trips_from_events(
        events,
        trip_calendars or set(),
        merge_gap_days=trip_merge_gap_days,
        trip_patterns=trip_patterns,
    )
    travel_days = sorted({
        day for trip in trips for day in trip.days_within(week_start, last_day)
    })

    blocked = sorted({
        day
        for day in week_days
        for event in events
        if event.calendar not in (trip_calendars or set())
        and not looks_like_travel(event, trip_patterns or [])
        and not is_routine(event.title, ignore_patterns)
        # A pencilled-in evening is not a commitment.
        and not event.shows_as_free
        and event.occupies_dinner(day, min_minutes=dinner_block_minutes)
    })

    availability = WeekAvailability(
        week_start=week_start,
        trips=trips,
        blocked_evenings=blocked,
        travel_days=travel_days,
    )

    weekend = shopping_weekend(week_start)
    away_for_the_shop = [
        trip for trip in trips if any(trip.covers(day) for day in weekend)
    ]
    if away_for_the_shop:
        availability.skip_week = True
        availability.skip_reason = (
            f"away over the shopping weekend ({away_for_the_shop[0].title or 'trip'})"
        )
        return availability

    if len(travel_days) >= TRAVEL_DAYS_THAT_WRITE_OFF_A_WEEK:
        availability.skip_week = True
        availability.skip_reason = f"{len(travel_days)} days travelling this week"
        return availability

    return availability
