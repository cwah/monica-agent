"""The unattended runner's decisions, with a fake clock and no Telegram.

Every path that can go wrong in the background must end in a message, and no
path may produce a second plan for a week that already has one.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from monica.graph.orchestrator import Orchestrator
from monica.graph.state import ApprovalDecision
from monica.health import Check, HealthReport, Status
from monica.integrations.memory import (
    InMemoryHouseholdRepository,
    InMemoryPantryRepository,
    InMemoryPlanRepository,
    InMemoryRecipeRepository,
    RecordingApprover,
    StaticCalendar,
)
from monica.runner import (
    Runner,
    in_planning_window,
    next_sunday,
    scheduler_day,
    weekday_index,
)

FRIDAY = date(2026, 11, 27)
SATURDAY = date(2026, 11, 28)
NEXT_WEEK = date(2026, 11, 29)

HEALTHY = HealthReport([Check("notion", Status.OK, "fine")])
BROKEN = HealthReport([Check("google calendar", Status.FAIL, "token dead", "sign in again")])


def runner(*, health=HEALTHY, today=FRIDAY, orchestrator=None):
    sent: list[str] = []
    orch = orchestrator or Orchestrator(
        households=InMemoryHouseholdRepository(),
        recipes=InMemoryRecipeRepository(),
        pantry=InMemoryPantryRepository(),
        calendar=StaticCalendar(),
        approver=RecordingApprover(),
        plans=InMemoryPlanRepository(),
    )
    clock = SimpleNamespace(today=today)
    r = Runner(
        orchestrator=orch,
        notify=lambda text: sent.append(text) or True,
        health=health if callable(health) else (lambda: health),
        clock=lambda: clock.today,
    )
    return r, sent, clock


# -- weekday conventions ------------------------------------------------------


def test_scheduler_days_count_from_sunday():
    """python-telegram-bot: 0 = Sunday. Python and household.yaml: 0 = Monday."""
    assert scheduler_day("sunday") == 0
    assert scheduler_day("Friday") == 5
    assert weekday_index("friday") == FRIDAY.weekday() == 4


def test_a_misspelt_day_is_refused_not_guessed():
    with pytest.raises(ValueError, match="not a weekday"):
        scheduler_day("fri")


def test_planning_window_runs_from_plan_day_to_saturday():
    assert in_planning_window(FRIDAY, "friday")
    assert in_planning_window(SATURDAY, "friday")
    assert not in_planning_window(NEXT_WEEK, "friday")  # Sunday: the week has begun
    assert not in_planning_window(date(2026, 11, 26), "friday")  # Thursday


def test_next_sunday_is_never_today():
    assert next_sunday(FRIDAY) == NEXT_WEEK
    assert next_sunday(NEXT_WEEK) == date(2026, 12, 6)


# -- weekly -------------------------------------------------------------------


def test_weekly_plans_next_week_when_healthy():
    r, sent, _ = runner()
    outcome = r.weekly()
    assert outcome.kind == "planned" and outcome.week == NEXT_WEEK
    assert outcome.state["plan"].cook_sessions
    assert not sent, "a healthy run sends only the approval message, which the job does"


def test_weekly_does_not_plan_on_broken_dependencies_and_says_why():
    r, sent, _ = runner(health=BROKEN)
    outcome = r.weekly()
    assert outcome.kind == "blocked"
    assert r.week_status(NEXT_WEEK) == "none", "nothing was planned"
    assert "can't plan" in sent[0] and "sign in again" in sent[0]


def test_weekly_never_plans_over_a_week_already_waiting():
    """A restart or a second trigger must not produce a competing plan."""
    r, _, _ = runner()
    first = r.weekly()
    second = r.weekly()
    assert first.kind == "planned"
    assert second.kind == "waiting"


def test_weekly_leaves_an_approved_week_alone():
    r, _, _ = runner()
    r.weekly()
    r.orchestrator.resume(NEXT_WEEK, ApprovalDecision(approved=True))
    assert r.weekly().kind == "approved"


class ExplodingOrchestrator:
    def state(self, week):
        return SimpleNamespace(values={}, next=())

    def plan_week(self, week):
        raise TimeoutError("Notion timed out")


def test_a_crash_while_planning_is_reported():
    r, sent, _ = runner(orchestrator=ExplodingOrchestrator())
    outcome = r.weekly()
    assert outcome.kind == "failed"
    assert "Notion timed out" in sent[-1] and "/plan" in sent[-1]


def test_a_crash_in_the_health_check_itself_is_reported():
    def crash():
        raise RuntimeError("boom")

    r, sent, _ = runner(health=crash)
    assert r.weekly().kind == "blocked"
    assert "health check itself failed" in sent[0]


# -- daily --------------------------------------------------------------------


def test_a_standing_problem_is_reported_once_not_every_morning():
    r, sent, _ = runner(health=BROKEN)
    r.daily()
    r.daily()
    r.daily()
    assert len(sent) == 1


def test_recovery_is_announced():
    reports = iter([BROKEN, HEALTHY])
    r, sent, _ = runner(health=lambda: next(reports))
    r.daily()
    r.daily()
    assert "working again" in sent[-1]


def test_the_weekly_run_always_alerts_even_about_a_known_problem():
    """The daily check may have already said it - but this is the run it blocks."""
    r, sent, _ = runner(health=BROKEN)
    r.daily()
    r.weekly()
    assert len(sent) == 2


def test_unapproved_plan_gets_one_reminder_the_day_before_the_first_order():
    r, sent, clock = runner()
    r.weekly()
    r.daily()  # Friday: two days out, no reminder yet
    assert not sent
    clock.today = SATURDAY
    r.daily()
    r.daily()
    reminders = [m for m in sent if "still waiting for approval" in m]
    assert len(reminders) == 1


def test_no_reminder_once_approved():
    r, sent, clock = runner()
    r.weekly()
    r.orchestrator.resume(NEXT_WEEK, ApprovalDecision(approved=True))
    clock.today = SATURDAY
    r.daily()
    assert not any("still waiting" in m for m in sent)
