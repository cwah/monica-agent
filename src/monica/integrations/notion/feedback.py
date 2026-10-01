"""Read and answer Notion comments.

Notion has no API to search comments, so finding them means asking page by page.
That is one request per row, which is slow enough to matter: a full sweep of
recipes, pantry, plans and grocery is well over a hundred calls. So the scan is
scoped - review recipes and plans by default, and reach for the rest explicitly.

A discussion counts as answered when Monica has replied in it. Keeping that
state in Notion rather than a local file means the human can see what has been
picked up just by looking at the page.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from ...models.feedback import Feedback, FeedbackBatch, FeedbackScope
from . import mappers
from .repository import _DataSourceBacked

log = logging.getLogger(__name__)


class NotionFeedbackRepository:
    def __init__(self, client, *, databases: dict[FeedbackScope, str], bot_user_id: str | None = None) -> None:
        self._client = client
        self._sources = {
            scope: _DataSourceBacked(client, db) for scope, db in databases.items() if db
        }
        self._bot_id = bot_user_id or self._whoami()

    def _whoami(self) -> str:
        try:
            return self._client.users.me().get("id", "")
        except Exception:  # noqa: BLE001 - only affects attribution
            log.exception("could not identify the integration user")
            return ""

    # -- read ------------------------------------------------------------

    def collect(self, scopes: list[FeedbackScope] | None = None) -> FeedbackBatch:
        wanted = scopes or [FeedbackScope.RECIPE, FeedbackScope.PLAN]
        batch = FeedbackBatch(collected_at=datetime.now(timezone.utc))

        for scope in wanted:
            source = self._sources.get(scope)
            if source is None:
                continue
            for page in self._pages(source):
                batch.pages_scanned += 1
                batch.items.extend(self._comments_on(page, scope))

        self._mark_answered(batch)
        return batch

    def _pages(self, source: _DataSourceBacked) -> list[dict]:
        pages, cursor = [], None
        while True:
            payload = {"data_source_id": source._ds, "page_size": 100}
            if cursor:
                payload["start_cursor"] = cursor
            response = self._client.data_sources.query(**payload)
            pages.extend(response.get("results", []))
            if not response.get("has_more"):
                return pages
            cursor = response.get("next_cursor")

    def _comments_on(self, page: dict, scope: FeedbackScope) -> list[Feedback]:
        try:
            results = self._client.comments.list(block_id=page["id"]).get("results", [])
        except Exception:  # noqa: BLE001 - one unreadable page must not stop the sweep
            log.exception("could not read comments on %s", page.get("id"))
            return []

        name = _page_name(page)
        out = []
        for comment in results:
            text = "".join(t.get("plain_text", "") for t in comment.get("rich_text", [])).strip()
            if not text:
                continue
            author = (comment.get("created_by") or {}).get("id", "")
            out.append(
                Feedback(
                    comment_id=comment["id"],
                    discussion_id=comment.get("discussion_id", ""),
                    scope=scope,
                    target_page_id=page["id"],
                    target_name=name,
                    text=text,
                    author_id=author,
                    created_at=_parse_time(comment.get("created_time")),
                    from_monica=bool(self._bot_id) and author == self._bot_id,
                )
            )
        return out

    def _mark_answered(self, batch: FeedbackBatch) -> None:
        """A discussion Monica has spoken in is considered picked up."""
        answered = {f.discussion_id for f in batch.items if f.from_monica}
        for item in batch.items:
            if item.discussion_id in answered and not item.from_monica:
                item.answered = True

    # -- write -----------------------------------------------------------

    def reply(self, discussion_id: str, text: str) -> bool:
        try:
            self._client.comments.create(
                discussion_id=discussion_id,
                rich_text=[{"type": "text", "text": {"content": text[:2000]}}],
            )
            return True
        except Exception:  # noqa: BLE001
            log.exception("could not reply to discussion %s", discussion_id)
            return False


def _page_name(page: dict) -> str:
    for prop in (page.get("properties") or {}).values():
        if prop.get("type") == "title":
            return mappers.read_rich_text(prop) or "(untitled)"
    return "(untitled)"


def _parse_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
