"""Check Google Calendar access, and show what a week looks like.

    .venv/bin/python scripts/check_calendar.py            # next planning week
    .venv/bin/python scripts/check_calendar.py 2026-11-08 # a specific Sunday
    .venv/bin/python scripts/check_calendar.py --list      # every calendar it can see

Run this first after setting up OAuth: it names the calendars it found, says
which it is reading, and prints the verdict for the week so you can check the
rules against what you know is in your diary.
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from monica.config import settings  # noqa: E402
from monica.rules.availability import TRIP_LOOKAROUND_DAYS, assess_week  # noqa: E402
from monica.seed import loader  # noqa: E402


def next_sunday(today: date | None = None) -> date:
    today = today or date.today()
    return today + timedelta(days=(6 - today.weekday()) % 7 or 7)


def main() -> int:
    creds = Path(settings.google_credentials_path)
    if not creds.exists():
        print(f"No {creds}. Set up OAuth first - see scripts/README.md.", file=sys.stderr)
        return 1

    from monica.integrations.calendar.google import GoogleCalendar

    household = loader.load_household()
    names = household.store.calendars

    calendar = GoogleCalendar.from_credentials(
        creds, Path(settings.google_token_path), calendar_names=names or None
    )

    if "--list" in sys.argv:
        print("Calendars this account can see:\n")
        for name, cid in sorted(calendar.available_calendars().items()):
            mark = ""
            if name in names:
                mark = "  <- reading"
            if name in household.store.trip_calendars:
                mark = "  <- reading, treated as travel"
            print(f"  {name:<36} {cid[:40]}{mark}")
        return 0

    try:
        resolved = calendar.resolve()
    except LookupError as exc:
        print(f"\n{exc}", file=sys.stderr)
        print("\nFix the names in seed/household.yaml under store.calendars.", file=sys.stderr)
        return 1

    week = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1][0].isdigit() \
        else next_sunday()
    print(f"Reading {', '.join(resolved)}\n")
    print(f"Week of {week:%b %-d %Y}")

    # Wider than the week so a trip's return leg is visible.
    events = calendar.events(
        week - timedelta(days=TRIP_LOOKAROUND_DAYS),
        week + timedelta(days=6 + TRIP_LOOKAROUND_DAYS),
    )
    verdict = assess_week(
        week,
        events,
        trip_calendars=set(household.store.trip_calendars),
        dinner_block_minutes=household.dinner_block_minutes,
        ignore_patterns=household.ignore_event_patterns,
        trip_merge_gap_days=household.trip_merge_gap_days,
        trip_patterns=household.trip_event_patterns,
    )

    print(f"  {verdict.summary()}\n")
    # Events are read three weeks either side to catch trip spans; only show
    # the trips that actually touch this week.
    week_end = week + timedelta(days=6)
    for trip in verdict.trips:
        if trip.end < week or trip.start > week_end:
            continue
        print(f"  away   {trip.start:%a %b %-d} - {trip.end:%a %b %-d}  {trip.title}")
    for day in verdict.week_days:
        if day in verdict.travel_days:
            state = "travelling"
        elif day in verdict.blocked_evenings:
            busy = [
                e.title
                for e in events
                if e.occupies_dinner(day, min_minutes=household.dinner_block_minutes)
            ]
            state = "dinner booked: " + ", ".join(busy[:2])
        else:
            state = "free"
        print(f"  {day:%a %b %-d}  {state}")

    if verdict.skip_week:
        print(f"\nNo plan would be made: {verdict.skip_reason}")
    else:
        cooks = verdict.cooks_supported(household.leftover_nights_per_cook)
        print(f"\n{min(cooks, household.cooks_per_week)} cooks would be planned "
              f"(of the usual {household.cooks_per_week})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
