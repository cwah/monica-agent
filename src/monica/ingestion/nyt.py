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

import html as html_mod
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Self

import httpx

from ..models.recipe import HouseholdModification

log = logging.getLogger(__name__)

BASE = "https://cooking.nytimes.com"
NOTES_PATH = "/api/v2/recipes/{recipe_id}/private_notes"
RECIPE_PATH = "/api/v2/users/me/recipes/{recipe_id}"
#: The Recipe Box's own listing, one folder at a time. (`user_relationships/
#: saved_recipes` looks like a list but is a lookup: a POST of ids the page
#: already has, answering which are saved. It cannot discover anything.)
COLLECTION_PATH = "/api/v2/users/me/search/recipe_box_search"
PAGE_SIZE = 48
#: 48 a page; far beyond any real folder, so hitting it means paging is broken.
MAX_PAGES = 100
TIMEOUT = 20


class NotAuthenticated(RuntimeError):
    """The cookie is missing, malformed or expired."""


class RecipeUnavailable(RuntimeError):
    """One recipe could not be read; the cookie itself may still be fine."""


@dataclass
class NoteSyncResult:
    recipe_id: str
    notes: list[HouseholdModification] = field(default_factory=list)
    #: True when the endpoint answered. False means we learned nothing, which is
    #: NOT the same as "no notes" and must never be written back as a deletion.
    fetched: bool = False
    error: str | None = None


@dataclass(frozen=True)
class SavedRecipe:
    id: str
    title: str
    url: str


@dataclass
class CollectionResult:
    """One Recipe Box folder, complete or not at all.

    `fetched=False` means we could not read the whole folder, which is NOT the
    same as an empty one: reporting a partial folder would make recipes look
    imported when they were simply on a page that failed to load.
    """

    collection_id: int
    name: str = ""
    recipes: list[SavedRecipe] = field(default_factory=list)
    fetched: bool = False
    error: str | None = None


def recipe_id_from_url(url: str | None) -> str | None:
    """NYT recipe ids are the leading digits of the URL slug."""
    if not url:
        return None
    match = re.search(r"/recipes/(\d+)", str(url))
    return match.group(1) if match else None


def to_plain_text(body: str) -> str:
    """Note bodies come back as HTML fragments.

    Line breaks are <br>, and links are anchors whose text is usually the URL
    itself. Leaving the markup in means the same note stored as plain text in
    Notion looks like a different note, and gets duplicated on every sync.
    """
    text = re.sub(r"<br\s*/?>", "\n", body, flags=re.IGNORECASE)
    text = re.sub(r"</p>\s*<p>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_mod.unescape(text)
    # Collapse runs of blank lines, keep single breaks.
    text = re.sub(r"\n{3,}", "\n\n", text)
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


def _to_date(value) -> date | None:
    """created_at is epoch milliseconds."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=UTC).date()
    except (TypeError, ValueError, OSError):
        return None


def cookie_header(cookie: str) -> str:
    """Accept either a bare NYT-S value or a complete Cookie header.

    Testing for "=" is not good enough: an NYT-S value is base64 and routinely
    contains padding, so a bare token was being sent as a whole header with no
    cookie name, producing a 403 that looks exactly like an expired session.
    A real header either names a cookie or separates several with ";".
    """
    value = cookie.strip()
    if ";" in value or value.lower().startswith("nyt-s="):
        return value
    return f"NYT-S={value}"


class NytCookingClient:
    def __init__(self, cookie: str, *, client: httpx.Client | None = None) -> None:
        if not cookie or not cookie.strip():
            raise NotAuthenticated("no NYT cookie configured (MONICA_NYT_COOKIE)")
        self._client = client or httpx.Client(
            base_url=BASE,
            timeout=TIMEOUT,
            follow_redirects=True,
            headers={
                "Cookie": cookie_header(cookie),
                "Accept": "application/json",
                # The API refuses requests with no Referer - a generic one from
                # the site is enough. Nothing here impersonates a browser; the
                # user agent says plainly what this is.
                "Referer": BASE + "/",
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
            body = to_plain_text(note.get("body") or "")
            if body:
                result.notes.append(
                    HouseholdModification(
                        note=body,
                        recorded_at=_to_date(note.get("created_at")),
                        source="nyt_private_note",
                    )
                )
        return result

    def collection(self, collection_id: int) -> CollectionResult:
        """Every recipe in one Recipe Box folder, following the pages."""
        result = CollectionResult(collection_id=collection_id)
        seen: dict[str, SavedRecipe] = {}
        listed = 0
        for page in range(1, MAX_PAGES + 1):
            try:
                response = self._client.get(COLLECTION_PATH, params={
                    "q": "", "per_page": PAGE_SIZE, "page": page, "collection_id": collection_id,
                })
            except httpx.HTTPError as exc:
                result.error = f"request failed on page {page}: {exc}"
                return result
            if response.status_code in (401, 403):
                raise NotAuthenticated(
                    f"NYT rejected the cookie ({response.status_code}) - it has probably expired"
                )
            if response.status_code != 200:
                result.error = f"HTTP {response.status_code} on page {page}"
                return result
            try:
                payload = response.json()
                items = payload["collectables"]
                total = int(payload["collectables_count"])
            except (ValueError, KeyError, TypeError):
                result.error = f"unexpected response on page {page} - cookie may be invalid"
                return result

            result.name = payload.get("name") or result.name
            listed += len(items)
            for item in items:
                if item.get("type") == "recipe" and item.get("id") is not None:
                    rid = str(item["id"])
                    seen[rid] = SavedRecipe(rid, item.get("name") or "", item.get("url") or "")
            if not items or listed >= total:
                break
        else:
            result.error = f"stopped after {MAX_PAGES} pages"
            return result

        if listed < total:
            result.error = f"folder lists {total} items but only {listed} came back"
            return result
        result.recipes = list(seen.values())
        result.fetched = True
        return result

    def recipe(self, recipe_id: str) -> dict:
        """The whole recipe from the user's own account: ingredients by part,
        numbered steps, yield, time, tags, rating. Raises on any failure - a
        half-read recipe must never be offered for import."""
        try:
            response = self._client.get(RECIPE_PATH.format(recipe_id=recipe_id))
        except httpx.HTTPError as exc:
            raise RecipeUnavailable(f"request failed: {exc}") from exc
        if response.status_code in (401, 403):
            raise NotAuthenticated(
                f"NYT rejected the cookie ({response.status_code}) - it has probably expired"
            )
        if response.status_code != 200:
            raise RecipeUnavailable(f"HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise RecipeUnavailable("expected JSON, got something else - cookie may be invalid") from exc
        if not isinstance(data, dict) or not data.get("name"):
            raise RecipeUnavailable("response has no recipe in it")
        return data

    def average_rating(self, recipe_id: str) -> tuple[float, int] | None:
        """The published reader average, as (stars, number of ratings).

        The household rates nearly everything it keeps a 5, so their own stars
        carry almost no signal; the public average actually separates recipes.
        """
        try:
            response = self._client.get(RECIPE_PATH.format(recipe_id=recipe_id))
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            rating = (response.json() or {}).get("rating") or {}
            stars, count = rating.get("value"), rating.get("total")
        except ValueError:
            return None
        if stars is None or count is None:
            return None
        try:
            return float(stars), int(count)
        except (TypeError, ValueError):
            return None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()
