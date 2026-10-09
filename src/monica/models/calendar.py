"""Calendar facts, and what they mean for a week's cooking.

Two questions the calendar answers, and they are different in kind:

- **Is this week worth planning at all?** If the household is away over the
  weekend the shop happens on, or away for much of the week, a plan is waste -
  food bought for nobody.
- **Which evenings are actually free?** An event between 5 and 8pm is dinner
  eaten elsewhere, so cooking for that night is food that goes off.

Trips come from a calendar synced out of TripIt, which has no usable API, so
they arrive as ordinary all-day events and are identified by which calendar they
came from rather than by anything in the event itself.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from pydantic import BaseModel, Field

#: Dinner. An event overlapping this means the evening is spoken for.
DINNER_START = time(17, 0)
DINNER_END = time(20, 0)


class CalendarEvent(BaseModel):
    """One event, from one named calendar."""

    start: datetime
    end: datetime
    title: str = ""
    calendar: str = ""
    all_day: bool = False
    #: Google's "show as free". A pencilled-in evening is not a commitment, so
    #: it does not displace dinner - but TripIt marks *everything* it syncs as
    #: free, so this must never be used to decide whether travel is real.
    shows_as_free: bool = False

    @property
    def days(self) -> list[date]:
        """Every date the event touches.

        An all-day event's end is exclusive in Google's model, which is why a
        one-day trip would otherwise read as zero days long.
        """
        first = self.start.date()
        last = (self.end.date() - timedelta(days=1)) if self.all_day else self.end.date()
        if last < first:
            last = first
        return [first + timedelta(days=i) for i in range((last - first).days + 1)]

    def dinner_overlap_minutes(self, day: date) -> int:
        """How much of 5-8pm on `day` this event consumes.

        Presence in the window is not enough to displace dinner: a 30-minute
        daycare pickup at 5pm clips the edge of it every single weekday, and
        treating that as "eating out" left two free evenings in a normal week.

        An all-day event contributes nothing here - a birthday or a deadline
        does not stop you cooking. Travel is handled separately.
        """
        if self.all_day or day not in self.days:
            return 0
        window_start = datetime.combine(day, DINNER_START, tzinfo=self.start.tzinfo)
        window_end = datetime.combine(day, DINNER_END, tzinfo=self.start.tzinfo)
        overlap = min(self.end, window_end) - max(self.start, window_start)
        return max(0, int(overlap.total_seconds() // 60))

    def occupies_dinner(self, day: date, *, min_minutes: int = 1) -> bool:
        return self.dinner_overlap_minutes(day) >= min_minutes


class TripWindow(BaseModel):
    """A period away from home."""

    start: date
    end: date = Field(description="Inclusive - the last day away")
    title: str = ""

    def covers(self, day: date) -> bool:
        return self.start <= day <= self.end

    def days_within(self, first: date, last: date) -> list[date]:
        day, out = max(self.start, first), []
        while day <= min(self.end, last):
            out.append(day)
            day += timedelta(days=1)
        return out


class WeekAvailability(BaseModel):
    """What the calendar says about one planning week."""

    week_start: date
    trips: list[TripWindow] = Field(default_factory=list)
    #: Evenings with something booked between 5 and 8pm.
    blocked_evenings: list[date] = Field(default_factory=list)
    #: Days spent travelling, within this week.
    travel_days: list[date] = Field(default_factory=list)

    skip_week: bool = False
    skip_reason: str = ""

    @property
    def week_days(self) -> list[date]:
        return [self.week_start + timedelta(days=i) for i in range(7)]

    @property
    def available_days(self) -> list[date]:
        """Evenings at home with nothing booked over dinner."""
        unavailable = set(self.blocked_evenings) | set(self.travel_days)
        return [day for day in self.week_days if day not in unavailable]

    def cooks_supported(self, leftover_nights: int) -> int:
        """How many cooks the free evenings can actually carry.

        A cook feeds its own night plus the leftover nights after it, so three
        cooks need six usable evenings. Planning three into a week with four
        free evenings produces food nobody eats.
        """
        per_cook = 1 + max(0, leftover_nights)
        return len(self.available_days) // per_cook

    def summary(self) -> str:
        if self.skip_week:
            return f"skipping: {self.skip_reason}"
        bits = [f"{len(self.available_days)}/7 evenings free"]
        if self.travel_days:
            bits.append(f"{len(self.travel_days)} travelling")
        if self.blocked_evenings:
            bits.append(f"{len(self.blocked_evenings)} booked over dinner")
        return ", ".join(bits)
