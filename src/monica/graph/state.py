"""The state object threaded through the execution graph.

One `PlanningState` per weekly planning run. Nodes receive it and return a
*partial* dict of updates, which LangGraph merges - so each node's contribution
is visible in isolation when you trace a run.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

from ..models import (
    BusySlot,
    Concern,
    DayLoad,
    GroceryEdit,
    GroceryList,
    HouseholdProfile,
    MealPlan,
    PantrySnapshot,
    Recipe,
    RuleViolation,
    WeekAvailability,
)


def _append(existing: list[Any] | None, new: list[Any] | None) -> list[Any]:
    """Reducer for fields that accumulate across nodes rather than overwrite."""
    return [*(existing or []), *(new or [])]


class SwapRequest(BaseModel):
    """Replace one cook and keep the rest of the week as it is.

    `day` None: Monica picks the cook that fits the week worst. `recipe_id`
    None: Monica picks the replacement, by the same scoring as any plan.
    """

    day: date | None = None
    recipe_id: str | None = None


class ApprovalDecision(BaseModel):
    """What the human said at the Telegram gate.

    Not every answer is approve or reject: a swap or a list edit changes the
    plan and comes back for approval again.
    """

    approved: bool
    decided_at: date | None = None
    decided_by: str | None = None
    feedback: str = ""
    #: Recipe ids the human rejected; the planner must avoid them on replan.
    rejected_recipe_ids: list[str] = Field(default_factory=list)
    swap: SwapRequest | None = None
    grocery_edits: list[GroceryEdit] = Field(default_factory=list)

    @property
    def revises(self) -> bool:
        """A change to this plan, not a verdict on it."""
        return not self.approved and (self.swap is not None or bool(self.grocery_edits))


class TraceEvent(BaseModel):
    """A human-readable record of what a node did and why."""

    node: str
    summary: str
    detail: dict[str, Any] = Field(default_factory=dict)


class PlanningState(TypedDict, total=False):
    """Weekly planning run state.

    `total=False` because nodes populate it progressively; only `week_start` and
    `household` are guaranteed present at entry.
    """

    # -- inputs ----------------------------------------------------------
    week_start: date
    household: HouseholdProfile

    # -- context retriever -----------------------------------------------
    pantry: PantrySnapshot
    busy_slots: list[BusySlot]
    day_loads: list[DayLoad]
    #: What the calendar says about this week - trips, booked evenings,
    #: and whether the week is worth planning at all.
    availability: WeekAvailability
    candidate_recipes: list[Recipe]
    #: Vegetable dishes that can be cooked beside a protein-only main. Not
    #: mains themselves - most have no protein. See `monica.pairing`.
    side_recipes: list[Recipe]
    #: (cook_date, recipe_id) from previous weeks. Drives the recency
    #: penalty and gives cadence rules a window wider than this week.
    cook_history: list[tuple[date, str]]

    # -- planner ---------------------------------------------------------
    plan: MealPlan
    revision: int
    excluded_recipe_ids: list[str]
    #: Set by the approval gate when the human asked to swap one cook; the
    #: planner then changes that cook only.
    swap_request: SwapRequest | None
    #: What the last swap did, in words, for the top of the next approval message.
    swap_note: str

    # -- guardrail -------------------------------------------------------
    violations: list[RuleViolation]

    # -- grocery ---------------------------------------------------------
    grocery_list: GroceryList
    #: The human's changes, applied on top of every recalculated list.
    grocery_edits: list[GroceryEdit]
    # -- quality check ---------------------------------------------------
    #: What the human should look at before approving. Not violations: the
    #: plan may be right, but it rests on something shaky.
    concerns: list[Concern]

    # -- approval --------------------------------------------------------
    approval: ApprovalDecision
    status: Literal["running", "awaiting_approval", "approved", "rejected", "revising", "failed"]

    # -- observability ---------------------------------------------------
    trace: Annotated[list[TraceEvent], _append]
    errors: Annotated[list[str], _append]


def recipe_lookup(state) -> dict[str, Recipe]:
    """Every recipe the plan can refer to, mains and sides, by id."""
    return {
        r.id: r
        for r in [*state.get("candidate_recipes", []), *state.get("side_recipes", [])]
    }


def initial_state(week_start: date, household: HouseholdProfile) -> PlanningState:
    return PlanningState(
        week_start=week_start,
        household=household,
        revision=0,
        excluded_recipe_ids=[],
        status="running",
        trace=[],
        errors=[],
    )
