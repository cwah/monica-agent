"""Rules Guardrail node.

Pure function of (plan, recipes, household) -> violations. No I/O, so it is the
easiest node to test and the one you should add a case to whenever a plan comes
out wrong.
"""

from __future__ import annotations

from ...models import PlanStatus, Recipe
from ...rules import dietary
from ..state import PlanningState, TraceEvent

#: Stop replanning after this many attempts and escalate to the human with the
#: violations attached, rather than looping forever on an unsatisfiable set.
MAX_REVISIONS = 3


def guardrail(state: PlanningState) -> dict:
    plan = state["plan"]
    recipes: dict[str, Recipe] = {r.id: r for r in state.get("candidate_recipes", [])}

    # Cadence rules look back past this week, so history is not optional:
    # without it the coconut fortnight limit could only ever catch two
    # coconut cooks in the same week.
    history = state.get("cook_history", [])
    violations = dietary.evaluate(plan, recipes, state["household"], history)
    plan.violations = violations
    blocking = [v for v in violations if v.blocking]
    plan.status = PlanStatus.GUARDRAIL_FAILED if blocking else PlanStatus.DRAFT

    return {
        "plan": plan,
        "violations": violations,
        "trace": [
            TraceEvent(
                node="guardrail",
                summary=f"{len(blocking)} blocking, {len(violations) - len(blocking)} advisory",
                detail={"violations": [v.message for v in violations]},
            )
        ],
    }


def route_after_guardrail(state: PlanningState) -> str:
    """Conditional edge: replan on blocking violations, else price the list.

    The recipes implicated in blocking violations are added to
    `excluded_recipe_ids` so the next planner pass cannot re-pick them.
    """
    plan = state["plan"]
    revision = state.get("revision", 0)

    if plan.is_clean:
        return "grocery_calculator"
    if revision >= MAX_REVISIONS:
        # Out of retries: let the human adjudicate rather than spin.
        return "grocery_calculator"
    return "meal_planner"


def prepare_revision(state: PlanningState) -> dict:
    """Runs between guardrail and a replan; records why we are going round again."""
    blocking = [v for v in state.get("violations", []) if v.blocking]
    newly_excluded = [v.recipe_id for v in blocking if v.recipe_id]
    return {
        "revision": state.get("revision", 0) + 1,
        "excluded_recipe_ids": [*state.get("excluded_recipe_ids", []), *newly_excluded],
        "trace": [
            TraceEvent(
                node="prepare_revision",
                summary=f"revision {state.get('revision', 0) + 1}: excluding {len(newly_excluded)}",
                detail={"reasons": [v.message for v in blocking]},
            )
        ],
    }
