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


def trips_from_events(events: list[CalendarEvent], trip_calendars: set[str]) -> list[TripWindow]:
    """Everything on a travel calendar is a trip.

    TripIt has no usable API, so trips reach us as ordinary all-day events on a
    synced calendar. Which calendar an event came from is the only reliable
    signal that it means "away" - the titles are free text.
    """
    trips: list[TripWindow] = []
    for event in events:
        if event.calendar not in trip_calendars:
            continue
        days = event.days
        if days:
            trips.append(TripWindow(start=days[0], end=days[-1], title=event.title))
    return trips


def shopping_weekend(week_start: date) -> list[date]:
    """The Saturday and Sunday the week's first shop depends on.

    The planning week begins on Sunday, which is also shopping day, so the
    weekend that matters is the Saturday before plus that Sunday. Away for
    either and the week starts with an empty fridge.
    """
    return [week_start - timedelta(days=1), week_start]


def assess_week(
    week_start: date,
    events: list[CalendarEvent],
    *,
    trip_calendars: set[str] | None = None,
) -> WeekAvailability:
    week_days = [week_start + timedelta(days=i) for i in range(7)]
    last_day = week_days[-1]

    trips = trips_from_events(events, trip_calendars or set())
    travel_days = sorted({
        day for trip in trips for day in trip.days_within(week_start, last_day)
    })

    blocked = sorted({
        day
        for day in week_days
        for event in events
        if event.calendar not in (trip_calendars or set()) and event.occupies_dinner(day)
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
