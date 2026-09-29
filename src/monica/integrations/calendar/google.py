"""Google Calendar adapter.

Only reads. The planner uses busy time to decide which evenings can absorb a
longer cook, so what matters is the shape of each day, not event details.

Multi-day events are expanded into per-day slots, otherwise a week-long trip
would register as a single busy Monday.
"""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path

from ...models import BusySlot

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]


class GoogleCalendar:
    def __init__(self, service, calendar_ids: list[str] | None = None) -> None:
        self._service = service
        self._calendar_ids = calendar_ids or ["primary"]

    @classmethod
    def from_credentials(
        cls,
        credentials_path: Path,
        token_path: Path,
        calendar_ids: list[str] | None = None,
    ) -> "GoogleCalendar":
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build

        creds = None
        if token_path.exists():
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
                creds = flow.run_local_server(port=0)
            token_path.write_text(creds.to_json())

        return cls(build("calendar", "v3", credentials=creds), calendar_ids)

    def busy_slots(self, start: dt.date, end: dt.date) -> list[BusySlot]:
        time_min = dt.datetime.combine(start, dt.time.min).isoformat() + "Z"
        time_max = dt.datetime.combine(end, dt.time.max).isoformat() + "Z"

        slots: list[BusySlot] = []
        for calendar_id in self._calendar_ids:
            try:
                response = (
                    self._service.events()
                    .list(
                        calendarId=calendar_id,
                        timeMin=time_min,
                        timeMax=time_max,
                        singleEvents=True,
                        orderBy="startTime",
                        maxResults=250,
                    )
                    .execute()
                )
            except Exception:  # noqa: BLE001 - a calendar outage must not block planning
                log.exception("calendar %s unavailable; planning without it", calendar_id)
                continue

            for event in response.get("items", []):
                if event.get("transparency") == "transparent":
                    continue  # marked "free"
                slots.extend(_to_slots(event, start, end))

        return slots


def _to_slots(event: dict, window_start: dt.date, window_end: dt.date) -> list[BusySlot]:
    start_raw = event.get("start", {})
    end_raw = event.get("end", {})
    title = event.get("summary", "(busy)")

    if "date" in start_raw:  # all-day
        first = dt.date.fromisoformat(start_raw["date"])
        last = dt.date.fromisoformat(end_raw.get("date", start_raw["date"]))
        out = []
        day = max(first, window_start)
        while day < last and day <= window_end:
            out.append(BusySlot(start=day, title=title, minutes=480, all_day=True))
            day += dt.timedelta(days=1)
        return out

    begin = dt.datetime.fromisoformat(start_raw["dateTime"])
    finish = dt.datetime.fromisoformat(end_raw["dateTime"])
    out = []
    day = begin.date()
    while day <= finish.date() and day <= window_end:
        if day >= window_start:
            day_start = max(begin, dt.datetime.combine(day, dt.time.min, tzinfo=begin.tzinfo))
            day_end = min(finish, dt.datetime.combine(day, dt.time.max, tzinfo=begin.tzinfo))
            minutes = max(0, int((day_end - day_start).total_seconds() // 60))
            out.append(BusySlot(start=day, title=title, minutes=minutes))
        day += dt.timedelta(days=1)
    return out
