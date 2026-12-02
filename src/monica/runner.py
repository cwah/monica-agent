"""What the unattended runner does, separated from how it is scheduled.

`scripts/run_monica.py` is a long-running process: the Telegram bot, plus two
scheduled jobs that call into this. Kept free of Telegram and the event loop so
every decision is testable with a fake clock:

- **Weekly**: check health, then plan next week and hand back the state for an
  approval message. Never plans over a week already waiting or approved -
  a restart, or a manual /plan, must not produce a second competing plan.
  /plan goes through the same `plan()`, so it shows a waiting plan again
  rather than replacing it.
- **Daily**: check health (alerting on change, not every day), and remind the
  human once if next week is still unapproved the day before the first order.

Every way this can fail ends in a message to the human. A background job that
fails silently is worse than no job, because it looks like it is working.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .health import HealthReport

log = logging.getLogger(__name__)

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def weekday_index(name: str) -> int:
    """Python's numbering, Monday = 0 - the one household.yaml uses."""
    try:
        return WEEKDAYS.index(name.strip().lower())
    except ValueError:
        raise ValueError(f"not a weekday: {name!r}") from None


def scheduler_day(name: str) -> int:
    """python-telegram-bot's numbering, Sunday = 0.

    The two conventions differ by one day, and mixing them up schedules the
    plan for the wrong morning without any error - so day names are the only
    thing configuration accepts, converted here and nowhere else.
    """
    return (weekday_index(name) + 1) % 7


def in_planning_window(today: date, plan_day: str) -> bool:
    """Whether the weekly plan should already exist for next Sunday.

    From the plan day through Saturday. A runner started in this window - after
    a reboot, say - plans at once rather than waiting a week for the next slot.
    """
    planned, now = weekday_index(plan_day), today.weekday()
    if planned == 6:
        return now == 6
    return planned <= now <= 5


def next_sunday(today: date) -> date:
    return today + timedelta(days=(6 - today.weekday()) % 7 or 7)


@dataclass
class Outcome:
    kind: str  # planned | blocked | waiting | approved | failed
    week: date
    state: dict[str, Any] | None = None
    detail: str = ""


@dataclass
class Runner:
    orchestrator: Any
    notify: Callable[[str], bool]
    health: Callable[[], HealthReport]
    clock: Callable[[], date] = date.today
    #: The last health alert sent, so a standing problem is reported once
    #: rather than every morning until someone fixes it.
    _last_alert: str = field(default="", init=False)
    _reminded: set[date] = field(default_factory=set, init=False)
    #: /plan and the weekly job run on different threads; without this both
    #: can see "none" and plan the same week twice.
    _planning: threading.Lock = field(default_factory=threading.Lock, init=False)

    # -- health ----------------------------------------------------------

    def preflight(self, *, always_alert: bool = False) -> bool:
        """True if planning can run. Alerts the human about anything wrong."""
        try:
            report = self.health()
        except Exception as exc:
            log.exception("health check crashed")
            self.notify(f"Monica's health check itself failed: {type(exc).__name__}: {exc}")
            return False

        if report.failures or report.warnings:
            alert = report.alert()
            if always_alert or alert != self._last_alert:
                self.notify(alert)
                self._last_alert = alert
        elif self._last_alert:
            self.notify("Monica: everything that was wrong is working again.")
            self._last_alert = ""
        return report.ok

    # -- what a week is doing -------------------------------------------

    def week_status(self, week: date) -> str:
        """none | waiting | approved"""
        snapshot = self.orchestrator.state(week)
        if snapshot is None or not getattr(snapshot, "values", None):
            return "none"
        if "approval_gate" in (snapshot.next or ()):
            return "waiting"
        if snapshot.values.get("status") == "approved":
            return "approved"
        return "none"

    # -- jobs ------------------------------------------------------------

    def weekly(self) -> Outcome:
        return self.plan(next_sunday(self.clock()))

    def plan(self, week: date) -> Outcome:
        """Plan `week` unless it already has a plan; never a second one.

        A waiting plan comes back with its state, so /plan can show it again.
        The weekly job ignores that: its approval message went out when the
        plan was made, and the daily job reminds about it.
        """
        with self._planning:
            return self._plan(week)

    def _plan(self, week: date) -> Outcome:
        status = self.week_status(week)
        if status == "waiting":
            return Outcome(status, week, state=dict(self.orchestrator.state(week).values))
        if status != "none":
            return Outcome(status, week, detail=f"week of {week} is already {status}")

        if not self.preflight(always_alert=True):
            return Outcome("blocked", week, detail="health check failed; alert sent")

        try:
            state = self.orchestrator.plan_week(week)
        except Exception as exc:
            log.exception("planning %s failed", week)
            self.notify(
                f"Planning the week of {week:%b %-d} failed: {type(exc).__name__}: {exc}\n"
                "Nothing was sent for approval. Send /plan once it is fixed."
            )
            return Outcome("failed", week, detail=str(exc))
        return Outcome("planned", week, state=state)

    def daily(self) -> None:
        self.preflight()

        today = self.clock()
        week = next_sunday(today)
        # The day before the week starts is the last moment to approve before
        # the first order; past it, the reminder is too late to be useful.
        if (
            week - today <= timedelta(days=1)
            and week not in self._reminded
            and self.week_status(week) == "waiting"
        ):
            self.notify(
                f"The plan for the week of {week:%b %-d} is still waiting for approval, "
                "and the first order is tomorrow. Approve or reject it in the message above, "
                "or send /plan to see it again."
            )
            self._reminded.add(week)
