"""Pantry Updater node.

Runs once a plan is approved, and records what the approval implies: the
staples on the list were bought on their order's date, and the stock the list
relied on is about to be used. Without this the pantry is a photograph - every
weekly staple is due every week whatever its cadence, and the same 2 lb in the
freezer covers every cook forever.

Approval is taken as the order being placed. When that is wrong the error is
toward buying: an unrecorded purchase brings a staple back a cycle early, and
stock drawn for a cook that never happened is simply bought again.

A failed write must not undo an approval the human has already given, so each
one is attempted separately and failures are reported rather than raised.
"""

from __future__ import annotations

import logging

from ...integrations.protocols import ApprovalPort, PantryRepository
from ..state import PlanningState, TraceEvent

log = logging.getLogger(__name__)


def build_pantry_node(pantry: PantryRepository, approver: ApprovalPort | None = None):
    def pantry_updater(state: PlanningState) -> dict:
        grocery = state["grocery_list"]
        week = grocery.week_start

        bought: list[str] = []
        used: list[str] = []
        failed: list[str] = []

        for order in grocery.orders:
            for line in order.lines:
                if not line.from_staple_rule:
                    continue
                try:
                    pantry.mark_purchased(line.name, order.place_on)
                    bought.append(f"{line.name} on {order.place_on:%a %b %-d}")
                except Exception as exc:
                    log.exception("could not record purchase of %s", line.name)
                    failed.append(f"record {line.name} as bought: {exc}")

        for draw in grocery.pantry_draws:
            try:
                if pantry.record_use(draw.name, draw.quantity, week_start=week):
                    used.append(f"{draw.quantity.humanized()} {draw.name}")
            except Exception as exc:
                log.exception("could not draw down %s", draw.name)
                failed.append(f"use {draw.quantity.humanized()} {draw.name}: {exc}")

        if failed and approver is not None:
            approver.notify(
                "Pantry not fully updated after approval - check these by hand:\n"
                + "\n".join(f"- {f}" for f in failed)
            )

        return {
            "errors": failed,
            "trace": [
                TraceEvent(
                    node="pantry_updater",
                    summary=(
                        f"{len(bought)} staples recorded as bought; "
                        f"{len(used)} pantry items drawn down; {len(failed)} failed"
                    ),
                    detail={"bought": bought, "used": used, "failed": failed},
                )
            ],
        }

    return pantry_updater
