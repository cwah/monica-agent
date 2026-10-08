"""Pull private notes from NYT Cooking with a session cookie.

Scraping the rendered page was unreliable in a specific and dangerous way: the
notes panel hydrates several seconds after the page is interactive, so reading
too early returns an empty list that is indistinguishable from "this recipe has
no notes". Writing that back would erase real notes.

The app's own JSON endpoint has no such ambiguity:

    GET /api/v2/recipes/{id}/private_notes  ->  [{id, uid, body, recipe_id, created_at}]

An empty array means genuinely no notes. That difference is why this exists.

**What this does not fetch.** The household's own star rating and the COOKED
badge are rendered by the app but exposed by no endpoint found - the obvious
candidates either 404 or return only aggregate ratings. Those are maintained by
`scripts/log_cook.py` instead, which is better anyway: a count Monica keeps is
real, where NYT's badge is a one-way boolean.

Authentication is the user's own `NYT-S` session cookie, for their own notes.
Put it in `.env` as `MONICA_NYT_COOKIE`; it expires every few weeks.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

import httpx

from ..models.recipe import HouseholdModification

log = logging.getLogger(__name__)

BASE = "https://cooking.nytimes.com"
NOTES_PATH = "/api/v2/recipes/{recipe_id}/private_notes"
TIMEOUT = 20


class NotAuthenticated(RuntimeError):
    """The cookie is missing, malformed or expired."""


@dataclass
class NoteSyncResult:
    recipe_id: str
    notes: list[HouseholdModification] = field(default_factory=list)
    #: True when the endpoint answered. False means we learned nothing, which is
    #: NOT the same as "no notes" and must never be written back as a deletion.
    fetched: bool = False
    error: str | None = None


def recipe_id_from_url(url: str | None) -> str | None:
    """NYT recipe ids are the leading digits of the URL slug."""
    if not url:
        return None
    match = re.search(r"/recipes/(\d+)", str(url))
    return match.group(1) if match else None


def _to_date(value) -> date | None:
    """created_at is epoch milliseconds."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).date()
    except (TypeError, ValueError, OSError):
        return None


class NytCookingClient:
    def __init__(self, cookie: str, *, client: httpx.Client | None = None) -> None:
        if not cookie or not cookie.strip():
            raise NotAuthenticated("no NYT cookie configured (MONICA_NYT_COOKIE)")
        # Accept either a bare NYT-S value or a full Cookie header.
        header = cookie if "=" in cookie else f"NYT-S={cookie}"
        self._client = client or httpx.Client(
            base_url=BASE,
            timeout=TIMEOUT,
            follow_redirects=True,
            headers={
                "Cookie": header,
                "Accept": "application/json",
                # Identifies this tool rather than impersonating a browser.
                "User-Agent": "Monica/0.1 (personal meal planner)",
            },
        )

    def private_notes(self, recipe_id: str) -> NoteSyncResult:
        result = NoteSyncResult(recipe_id=recipe_id)
        try:
            response = self._client.get(NOTES_PATH.format(recipe_id=recipe_id))
        except httpx.HTTPError as exc:
            result.error = f"request failed: {exc}"
            return result

        if response.status_code in (401, 403):
            raise NotAuthenticated(
                f"NYT rejected the cookie ({response.status_code}) - it has probably expired"
            )
        if response.status_code != 200:
            result.error = f"HTTP {response.status_code}"
            return result

        try:
            payload = response.json()
        except ValueError:
            # An HTML body here means we were served a login page, not JSON.
            result.error = "expected JSON, got something else - cookie may be invalid"
            return result

        if not isinstance(payload, list):
            result.error = f"unexpected payload type {type(payload).__name__}"
            return result

        result.fetched = True
        for note in payload:
            body = (note.get("body") or "").strip()
            if body:
                result.notes.append(
                    HouseholdModification(
                        note=body,
                        recorded_at=_to_date(note.get("created_at")),
                        source="nyt_private_note",
                    )
                )
        return result

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "NytCookingClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
