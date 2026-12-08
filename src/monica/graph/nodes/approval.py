"""Human-in-the-loop Approval node.

Uses LangGraph's `interrupt()`. The node pushes the plan and list to Telegram,
then the graph *suspends* - the process can exit entirely. When the human taps a
button, the bot's callback handler resumes the graph from a checkpointer with
`Command(resume=...)`, and execution continues inside this same function.

This is why a durable checkpointer (SqliteSaver / PostgresSaver) is required in
production: an in-memory one loses the run if the process restarts while waiting
for a human, which may be hours.
"""

from __future__ import annotations

from langgraph.types import interrupt

from ...integrations.protocols import ApprovalPort, PlanRepository
from ...models import PlanStatus
from ..state import ApprovalDecision, PlanningState, TraceEvent


def build_approval_node(approver: ApprovalPort, plans: PlanRepository | None = None):
    def approval_gate(state: PlanningState) -> dict:
        plan = state["plan"]
        grocery = state["grocery_list"]

        # Persist the draft first, so the human is approving something durable
        # and inspectable in Notion rather than a message that scrolls away.
        if plans is not None:
            plan = plans.save_plan(plan)
            grocery = plans.save_grocery_list(grocery)

        plan.status = PlanStatus.AWAITING_APPROVAL
        token = approver.request_approval(plan, grocery)

        # Suspend. `payload` is what the bot renders; the resume value is the
        # human's decision.
        raw = interrupt(
            {
                "token": token,
                "week_start": plan.week_start.isoformat(),
                "cooks": [
                    {
                        "day": s.day.isoformat(),
                        "recipe_id": s.recipe_id,
                        "scale": str(s.scale),
                    }
                    for s in plan.cook_sessions
                ],
                "advisories": [v.message for v in plan.violations],
                "grocery_line_count": len(grocery.all_lines),
                "needs_review": [line.name for line in grocery.review_needed],
                "concerns": [c.message for c in state.get("concerns", [])],
            }
        )

        decision = raw if isinstance(raw, ApprovalDecision) else ApprovalDecision(**raw)

        if decision.revises:
            # A change to this plan: it goes round once more and comes back
            # here for approval, so nothing is saved as decided.
            edits = [*state.get("grocery_edits", []), *decision.grocery_edits]
            return {
                "plan": plan,
                "approval": decision,
                "status": "revising",
                "swap_request": decision.swap,
                "swap_note": "",
                "grocery_edits": edits,
                "trace": [
                    TraceEvent(
                        node="approval_gate",
                        summary=(
                            "human asked for a swap"
                            if decision.swap
                            else f"human edited the list ({len(decision.grocery_edits)})"
                        ),
                        detail={
                            "swap": decision.swap.model_dump(mode="json") if decision.swap else None,
                            "edits": [e.describe() for e in decision.grocery_edits],
                        },
                    )
                ],
            }

        if decision.approved:
            plan.status = PlanStatus.APPROVED
            status = "approved"
        else:
            plan.status = PlanStatus.REJECTED
            status = "rejected"

        if plans is not None:
            plans.save_plan(plan)

        return {
            "plan": plan,
            "approval": decision,
            "status": status,
            "swap_request": None,
            "swap_note": "",
            "excluded_recipe_ids": [
                *state.get("excluded_recipe_ids", []),
                *decision.rejected_recipe_ids,
            ],
            "trace": [
                TraceEvent(
                    node="approval_gate",
                    summary=f"human {status}",
                    detail={"feedback": decision.feedback},
                )
            ],
        }

    return approval_gate


def route_after_approval(state: PlanningState) -> str:
    """Approved plans update the pantry; rejections go back to the planner once more."""
    decision = state.get("approval")
    if decision is None:
        return "__end__"
    # Not bounded by `revision`: each one is a human's tap, and a swap or an
    # edit should never be what ends the run.
    if decision.swap is not None and not decision.approved:
        return "meal_planner"
    if decision.grocery_edits and not decision.approved:
        return "grocery_calculator"
    if decision.approved:
        return "pantry_updater"
    if state.get("revision", 0) >= 3:
        return "__end__"
    return "prepare_revision"
