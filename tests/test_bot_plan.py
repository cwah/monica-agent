"""The bot's /plan command goes through the runner, like the weekly job.

It used to call plan_week directly: a second /plan replaced the plan waiting
for approval, and the reminder telling you to "send /plan to see it again"
would have done exactly that.
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

from monica.graph.state import ApprovalDecision
from monica.integrations.telegram.bot import MonicaBot
from tests.test_runner import BROKEN, NEXT_WEEK, runner

CHAT = 42


class CountingOrchestrator:
    """Wraps the real orchestrator, counting (and optionally slowing) plans."""

    def __init__(self, inner, delay: float = 0.0) -> None:
        self._inner = inner
        self._delay = delay
        self.plans = 0

    def plan_week(self, week):
        self.plans += 1
        time.sleep(self._delay)
        return self._inner.plan_week(week)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _setup(**kwargs):
    r, alerts, _ = runner(**kwargs)
    r.orchestrator = CountingOrchestrator(r.orchestrator)
    bot = MonicaBot(token="t", allowed_chat_ids=[CHAT], orchestrator=r.orchestrator,
                    recipes=None, runner=r)
    shown: list = []

    async def send_approval(chat, ctx, state, week):
        shown.append((week, state["plan"]))

    bot._send_approval = send_approval
    return bot, r, alerts, shown


def _plan(bot, *args):
    replies: list[str] = []

    async def reply_text(text, **_):
        replies.append(text)

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=CHAT),
        message=SimpleNamespace(reply_text=reply_text),
    )
    asyncio.run(bot.cmd_plan(update, SimpleNamespace(args=list(args))))
    return replies


def test_plan_plans_next_week_and_sends_it_for_approval():
    bot, r, _, shown = _setup()
    _plan(bot)
    assert [week for week, _ in shown] == [NEXT_WEEK]
    assert r.week_status(NEXT_WEEK) == "waiting"


def test_a_second_plan_shows_the_waiting_plan_instead_of_replacing_it():
    bot, r, _, shown = _setup()
    _plan(bot)
    replies = _plan(bot)
    assert r.orchestrator.plans == 1, "the waiting plan must not be replanned"
    assert "already waiting" in replies[-1]
    first, again = shown[0][1], shown[1][1]
    assert again.cook_sessions == first.cook_sessions, "the same plan, shown again"


def test_an_approved_week_is_left_alone():
    bot, r, _, shown = _setup()
    _plan(bot)
    r.orchestrator.resume(NEXT_WEEK, ApprovalDecision(approved=True))
    replies = _plan(bot)
    assert r.orchestrator.plans == 1
    assert "already approved" in replies[-1]
    assert len(shown) == 1


def test_plan_checks_health_first_and_the_alert_says_why():
    bot, r, alerts, shown = _setup(health=BROKEN)
    _plan(bot)
    assert r.orchestrator.plans == 0 and not shown
    assert "sign in again" in alerts[-1]


def test_an_explicit_week_is_honoured():
    bot, _, _, shown = _setup()
    _plan(bot, "2026-12-06")
    assert shown[0][0].isoformat() == "2026-12-06"


def test_plan_and_the_weekly_job_at_once_make_one_plan():
    """/plan and the scheduled job run on different threads."""
    r, _, _ = runner()
    r.orchestrator = CountingOrchestrator(r.orchestrator, delay=0.2)
    outcomes = []
    threads = [threading.Thread(target=lambda: outcomes.append(r.plan(NEXT_WEEK)))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert r.orchestrator.plans == 1
    assert sorted(o.kind for o in outcomes) == ["planned", "waiting"]


def test_the_plan_command_uses_the_household_clock():
    """The server runs on UTC, which is already Sunday on a Saturday evening."""
    bot, r, _, shown = _setup()
    r.clock = lambda: NEXT_WEEK.replace(day=NEXT_WEEK.day - 1)  # Saturday, locally
    _plan(bot)
    assert shown[0][0] == NEXT_WEEK
