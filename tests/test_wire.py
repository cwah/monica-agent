"""Wiring must degrade cleanly, and the approval interrupt must survive a restart."""

from datetime import date

import pytest

from monica.graph.state import ApprovalDecision
from monica.wire import build

WEEK = date(2026, 10, 4)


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


def test_interrupt_survives_a_new_orchestrator(tmp_path, monkeypatch):
    """The human may take hours to approve; the run must outlive the process.

    Two separate Orchestrator instances over one on-disk checkpointer stands in
    for a restart - the second never saw the first's in-memory state.
    """
    from monica.config import settings

    monkeypatch.setattr(settings, "checkpoint_db", tmp_path / "ckpt.sqlite")

    first, _ = build(durable=True)
    planned = first.plan_week(WEEK)
    assert planned["plan"].status.value == "awaiting_approval"

    second, _ = build(durable=True)
    snapshot = second.state(WEEK)
    assert snapshot.values["plan"].week_start == WEEK
    assert "approval_gate" in snapshot.next

    resumed = second.resume(WEEK, ApprovalDecision(approved=True, decided_at=WEEK))
    assert resumed["plan"].status.value == "approved"
