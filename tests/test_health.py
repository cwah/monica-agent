"""Pre-flight checks and the Telegram notifier, against fakes.

The point of the health check is that each failure arrives as a message naming
the fix. These pin that for the failures that have actually happened: a dead
Google token, a Notion schema behind the code, and nowhere to send alerts.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from monica.health import (
    HealthReport,
    Status,
    check_google,
    check_notion,
    check_telegram,
)
from monica.integrations.calendar import google
from monica.integrations.notion.schema import SCHEMAS
from monica.integrations.telegram.notify import MAX_LENGTH, TelegramNotifier

# -- google -------------------------------------------------------------------


def test_dead_google_token_fails_fast_with_the_fix(tmp_path, monkeypatch):
    """Before, a dead token opened a browser flow - a hang, unattended."""
    creds = tmp_path / "credentials.json"
    creds.write_text("{}")

    def refuse(*_a, **kw):
        assert kw.get("interactive") is False, "the health check must never open a browser"
        raise google.CalendarAuthError("Google rejected the saved token (invalid_grant)")

    monkeypatch.setattr(google, "load_credentials", refuse)
    check = check_google(creds, tmp_path / "token.json", ["Kids"])
    assert check.status is Status.FAIL
    assert "invalid_grant" in check.detail
    assert "check_calendar.py --list" in check.fix and "publish" in check.fix


def test_missing_token_is_refused_when_not_interactive(tmp_path):
    with pytest.raises(google.CalendarAuthError, match="no usable Google token"):
        google.load_credentials(tmp_path / "c.json", tmp_path / "missing.json", interactive=False)


def test_missing_credentials_file_says_how_to_make_one(tmp_path):
    check = check_google(tmp_path / "nope.json", tmp_path / "token.json", [])
    assert check.status is Status.FAIL and "OAuth" in check.fix


# -- notion -------------------------------------------------------------------


class FakeNotionSchema:
    def __init__(self, properties: dict[str, dict], *, token_ok: bool = True):
        self._props = properties
        self._token_ok = token_ok
        self.users = self
        self.databases = self
        self.data_sources = self

    def me(self):
        if not self._token_ok:
            raise RuntimeError("API token is invalid")
        return {"id": "bot"}

    def retrieve(self, database_id=None, data_source_id=None):
        if database_id is not None:
            return {"data_sources": [{"id": f"ds-{database_id}"}]}
        name = data_source_id.removeprefix("ds-")
        return {"properties": self._props[name]}


def all_databases() -> dict[str, str]:
    return {name: name for name in SCHEMAS}


def test_notion_schema_behind_the_code_names_the_missing_property():
    props = {name: dict(schema) for name, schema in SCHEMAS.items()}
    del props["Pantry"]["Verified On"]
    checks = {c.name: c for c in check_notion(FakeNotionSchema(props), all_databases())}
    pantry = checks["notion Pantry"]
    assert pantry.status is Status.FAIL
    assert "Verified On" in pantry.detail and "bootstrap_notion.py" in pantry.fix
    assert checks["notion Recipes"].status is Status.OK


def test_notion_rejected_token_is_one_failure_not_four():
    checks = check_notion(FakeNotionSchema({}, token_ok=False), all_databases())
    assert [c.status for c in checks] == [Status.FAIL]
    assert "MONICA_NOTION_TOKEN" in checks[0].fix


def test_unconfigured_notion_database_fails():
    props = {name: dict(schema) for name, schema in SCHEMAS.items()}
    dbs = all_databases()
    dbs["Grocery List"] = ""
    checks = {c.name: c for c in check_notion(FakeNotionSchema(props), dbs)}
    assert checks["notion Grocery List"].status is Status.FAIL
    assert "MONICA_NOTION_GROCERY_DB" in checks["notion Grocery List"].fix


# -- telegram -----------------------------------------------------------------


def recording_transport(status: int = 200):
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getMe"):
            return httpx.Response(status, json={"ok": True, "result": {"username": "monica_bot"}})
        sent.append(json.loads(request.content))
        return httpx.Response(status, json={"ok": status == 200})

    return httpx.Client(transport=httpx.MockTransport(handler)), sent


def test_unconfigured_telegram_is_a_failure_not_a_silent_log():
    check = check_telegram("", [])
    assert check.status is Status.FAIL and "nowhere to go" in check.detail


def test_telegram_check_names_the_bot():
    http, _ = recording_transport()
    assert check_telegram("t", [1], http=http).detail.startswith("@monica_bot")


def test_notifier_sends_plain_text_to_every_allowed_chat():
    http, sent = recording_transport()
    assert TelegramNotifier("t", [1, 2], client=http).send("pantry_updater failed: *x_y")
    assert [m["chat_id"] for m in sent] == [1, 2]
    assert "parse_mode" not in sent[0], "an error message is not valid Markdown"


def test_notifier_truncates_rather_than_being_refused():
    http, sent = recording_transport()
    TelegramNotifier("t", [1], client=http).send("x" * (MAX_LENGTH * 2))
    assert len(sent[0]["text"]) <= MAX_LENGTH


def test_notifier_reports_failure_without_raising():
    http, _ = recording_transport(status=403)
    assert not TelegramNotifier("t", [1], client=http).send("hello")


# -- report -------------------------------------------------------------------


def test_alert_lists_only_problems_with_their_fixes():
    from monica.health import Check

    report = HealthReport(
        [
            Check("google calendar", Status.OK, "reading Kids"),
            Check("notion Pantry", Status.FAIL, "missing properties ['Verified On']", "run bootstrap"),
            Check("nyt cooking", Status.WARN, "cookie expired", "copy a fresh one"),
        ]
    )
    assert not report.ok
    alert = report.alert()
    assert alert.startswith("Monica can't plan")
    assert "google" not in alert
    assert "Fix: run bootstrap" in alert and "Fix: copy a fresh one" in alert


def test_warnings_alone_do_not_block_planning():
    from monica.health import Check

    report = HealthReport([Check("nyt cooking", Status.WARN, "cookie expired")])
    assert report.ok and report.alert().startswith("Monica will plan")


def test_health_script_is_read_only():
    """It runs on a schedule against the live workspace; it must not write."""
    source = (Path(__file__).parents[1] / "src/monica/health.py").read_text()
    for verb in ("pages.create", "pages.update", "data_sources.update", "blocks.children.append"):
        assert verb not in source
