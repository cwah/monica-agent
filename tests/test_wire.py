"""Wiring must degrade cleanly, and the approval interrupt must survive a restart.

These tests force the unconfigured path. Without that they read whatever is in
the developer's `.env` and, once Notion is set up, quietly start hitting the
live workspace - slow, network-dependent, and writing to real data.
"""

from datetime import date

import pytest

from monica.config import settings
from monica.graph.state import ApprovalDecision
from monica.wire import build

WEEK = date(2026, 10, 4)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    """Blank every credential so `build()` takes the in-memory path."""
    for field in (
        "notion_token",
        "notion_recipes_db",
        "notion_pantry_db",
        "notion_plans_db",
        "notion_grocery_db",
    ):
        monkeypatch.setattr(settings, field, "")
    monkeypatch.setattr(settings, "google_credentials_path", tmp_path / "absent.json")
    monkeypatch.setattr(settings, "checkpoint_db", tmp_path / "ckpt.sqlite")


def test_unconfigured_build_still_plans():
    """With no Notion token and no calendar, the planner runs off the YAML seed."""
    orch, report = build(durable=False)
    assert report.parts["notion"] == "stub"
    assert not report.all_live
    state = orch.plan_week(WEEK)
    assert len(state["plan"].cook_sessions) == 3


def test_report_names_every_integration():
    _, report = build(durable=False)
    assert {"notion", "household", "calendar", "approval"} <= set(report.parts)
    assert report.notes, "a stubbed build should say what is missing"


def test_interrupt_survives_a_new_orchestrator():
    """The human may take hours to approve; the run must outlive the process.

    Two separate Orchestrator instances over one on-disk checkpointer stands in
    for a restart - the second never saw the first's in-memory state.
    """
    first, _ = build(durable=True)
    planned = first.plan_week(WEEK)
    assert planned["plan"].status.value == "awaiting_approval"

    second, _ = build(durable=True)
    snapshot = second.state(WEEK)
    assert snapshot.values["plan"].week_start == WEEK
    assert "approval_gate" in snapshot.next

    resumed = second.resume(WEEK, ApprovalDecision(approved=True, decided_at=WEEK))
    assert resumed["plan"].status.value == "approved"
