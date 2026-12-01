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

from ...models import BusySlot, CalendarEvent

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]


class CalendarAuthError(RuntimeError):
    """The saved Google token is missing or no longer accepted."""


#: What to tell a human when the token is dead. An OAuth app left in Testing
#: mode issues refresh tokens that expire after 7 days, which is the usual cause.
REAUTH_FIX = (
    "sign in again: delete token.json and run scripts/check_calendar.py --list "
    "on a machine with a browser, then copy token.json to wherever Monica runs. "
    "If this recurs weekly, publish the OAuth app (Cloud console -> OAuth consent "
    "screen) - Testing-mode tokens expire after 7 days."
)


def _save_token(token_path: Path, creds) -> None:
    """Owner-only: the token reads the whole calendar until revoked."""
    token_path.write_text(creds.to_json())
    token_path.chmod(0o600)


def load_credentials(credentials_path: Path, token_path: Path, *, interactive: bool = True):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save_token(token_path, creds)
            return creds
        except RefreshError as exc:
            if not interactive:
                raise CalendarAuthError(f"Google rejected the saved token ({exc})") from exc
            log.warning("saved Google token rejected; signing in again")
    elif not interactive:
        raise CalendarAuthError(f"no usable Google token at {token_path}")

    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
    creds = flow.run_local_server(port=0)
    _save_token(token_path, creds)
    return creds


class GoogleCalendar:
    """Reads a named set of calendars.

    Calendars are configured by their display name - "Kids", "Trips" - because
    that is what a person sees in Google Calendar; the ids are opaque strings.
    Names are resolved once against the calendar list, and a name that matches
    nothing is reported rather than silently contributing no events.
    """

    def __init__(
        self,
        service,
        calendar_ids: list[str] | None = None,
        *,
        calendar_names: list[str] | None = None,
    ) -> None:
        self._service = service
        self._names = calendar_names or []
        self._resolved: dict[str, str] | None = None
        self._calendar_ids = calendar_ids or ([] if calendar_names else ["primary"])

    # -- name resolution -------------------------------------------------

    def available_calendars(self) -> dict[str, str]:
        """Every calendar the account can see, as {name: id}."""
        found: dict[str, str] = {}
        page = None
        while True:
            response = self._service.calendarList().list(pageToken=page).execute()
            for entry in response.get("items", []):
                name = entry.get("summaryOverride") or entry.get("summary") or ""
                if name:
                    found[name] = entry["id"]
            page = response.get("nextPageToken")
            if not page:
                return found

    def resolve(self) -> dict[str, str]:
        """{name: id} for the configured names. Raises if a name is unknown."""
        if self._resolved is not None:
            return self._resolved
        if not self._names:
            self._resolved = {cid: cid for cid in self._calendar_ids}
            return self._resolved

        available = self.available_calendars()
        lowered = {name.lower(): (name, cid) for name, cid in available.items()}
        resolved: dict[str, str] = {}
        missing: list[str] = []
        for wanted in self._names:
            hit = lowered.get(wanted.lower())
            if hit is None:
                missing.append(wanted)
            else:
                resolved[hit[0]] = hit[1]
        if missing:
            raise LookupError(
                f"no calendar named {missing}; this account can see: {sorted(available)}"
            )
        self._resolved = resolved
        return resolved

    @classmethod
    def from_credentials(
        cls,
        credentials_path: Path,
        token_path: Path,
        calendar_ids: list[str] | None = None,
        *,
        calendar_names: list[str] | None = None,
        interactive: bool = True,
    ) -> GoogleCalendar:
        """Authorise from `token_path`, signing in through a browser if needed.

        With `interactive=False` a missing or dead token raises instead. The
        browser flow waits for a sign-in that, on an unattended machine, never
        comes - a background run would hang rather than fail.
        """
        from googleapiclient.discovery import build

        creds = load_credentials(credentials_path, token_path, interactive=interactive)
        return cls(
            build("calendar", "v3", credentials=creds),
            calendar_ids,
            calendar_names=calendar_names,
        )

    def _raw_events(self, start: dt.date, end: dt.date) -> list[tuple[str, dict]]:
        """(calendar name, event) for everything in the window."""
        time_min = dt.datetime.combine(start, dt.time.min).isoformat() + "Z"
        time_max = dt.datetime.combine(end, dt.time.max).isoformat() + "Z"

        out: list[tuple[str, dict]] = []
        for name, calendar_id in self.resolve().items():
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
            except Exception:
                log.exception("calendar %s unavailable", name)
                continue
            # Deliberately no transparency filter here. TripIt marks every
            # event it syncs as "free", including the all-day summaries that
            # are the only reliable record of a trip - dropping them meant a
            # camping weekend was invisible. The flag is carried on the event
            # so the dinner rule can still ignore non-commitments.
            out.extend((name, event) for event in response.get("items", []))
        return out

    @staticmethod
    def _local_naive(value: dt.datetime) -> dt.datetime:
        """Wall-clock local time, without a timezone.

        Every rule here is about the clock on the kitchen wall - dinner is 5pm
        where you are. Google returns timed events with an offset and all-day
        events without one, and mixing the two is not comparable at all, so
        both are normalised to local naive.
        """
        if value.tzinfo is None:
            return value
        return value.astimezone().replace(tzinfo=None)

    def events(self, start: dt.date, end: dt.date) -> list[CalendarEvent]:
        """Individual events, tagged with the calendar they came from."""
        parsed: list[CalendarEvent] = []
        for name, event in self._raw_events(start, end):
            begin_raw, finish_raw = event.get("start", {}), event.get("end", {})
            title = event.get("summary", "")
            if "date" in begin_raw:
                try:
                    begin = dt.datetime.fromisoformat(begin_raw["date"])
                    finish = dt.datetime.fromisoformat(
                        finish_raw.get("date", begin_raw["date"])
                    )
                except ValueError:
                    continue
                parsed.append(
                    CalendarEvent(
                        start=begin,
                        end=finish,
                        title=title,
                        calendar=name,
                        all_day=True,
                        shows_as_free=event.get("transparency") == "transparent",
                    )
                )
                continue
            try:
                begin = dt.datetime.fromisoformat(begin_raw["dateTime"])
                finish = dt.datetime.fromisoformat(finish_raw["dateTime"])
            except (KeyError, ValueError):
                continue
            parsed.append(
                CalendarEvent(
                    start=self._local_naive(begin),
                    end=self._local_naive(finish),
                    title=title,
                    calendar=name,
                    shows_as_free=event.get("transparency") == "transparent",
                )
            )
        return parsed

    def busy_slots(self, start: dt.date, end: dt.date) -> list[BusySlot]:
        time_min = dt.datetime.combine(start, dt.time.min).isoformat() + "Z"
        time_max = dt.datetime.combine(end, dt.time.max).isoformat() + "Z"

        slots: list[BusySlot] = []
        for calendar_id in self.resolve().values():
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
            except Exception:
                log.exception("calendar %s unavailable; planning without it", calendar_id)
                continue

            for event in response.get("items", []):
                if event.get("transparency") == "transparent":
                    continue  # busyness is about committed time only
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
