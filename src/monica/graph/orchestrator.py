r"""The execution graph.

    context_retriever
           |
           v
     meal_planner  <-------------+
           |                     |
           v                     |
       guardrail                 |
       /        \                |
 clean |          | blocking     |
       |          v              |
       |    prepare_revision ----+
       v
 grocery_calculator
           |
           v
     quality_check  (what should the human look at?)
           |
           v
     approval_gate  (interrupt - human decides on Telegram)
       /        \
 approved      rejected -> prepare_revision -> meal_planner
       |        swap     -> meal_planner (that one cook only)
       |        edit     -> grocery_calculator (the human's changes on top)
       |
 pantry_updater  (staples bought, stock drawn down)
       |
      END

Two loops, both bounded:

- **Guardrail loop** - the machine rejects its own plan. Bounded by
  `MAX_REVISIONS`; on exhaustion it proceeds to the human with violations
  attached rather than spinning.
- **Approval loop** - the human rejects the plan. Also bounded, and the human's
  rejected recipes are excluded before replanning.

`build_graph` takes its adapters as arguments, so tests construct the same graph
over fakes.
"""

from __future__ import annotations

from datetime import date

from langgraph.graph import END, START, StateGraph

from ..integrations.protocols import (
    ApprovalPort,
    CalendarPort,
    HouseholdRepository,
    LLMPort,
    PantryRepository,
    PlanRepository,
    RecipeRepository,
)
from .nodes.approval import build_approval_node, route_after_approval
from .nodes.context import build_context_node
from .nodes.grocery import build_grocery_node
from .nodes.guardrail import guardrail, prepare_revision, route_after_guardrail
from .nodes.pantry import build_pantry_node
from .nodes.planner import build_planner_node
from .nodes.quality import quality_check
from .serde import build_memory_checkpointer
from .state import PlanningState, initial_state


def build_graph(
    *,
    recipes: RecipeRepository,
    pantry: PantryRepository,
    calendar: CalendarPort,
    approver: ApprovalPort,
    plans: PlanRepository | None = None,
    llm: LLMPort | None = None,
    checkpointer=None,
):
    """Compile the planning graph.

    `checkpointer` must be durable in production - the approval interrupt can
    last hours. `MemorySaver` is the default only so the graph is runnable
    out of the box.
    """
    graph = StateGraph(PlanningState)

    graph.add_node("context_retriever", build_context_node(recipes, pantry, calendar, plans))
    graph.add_node("meal_planner", build_planner_node(llm))
    graph.add_node("guardrail", guardrail)
    graph.add_node("prepare_revision", prepare_revision)
    graph.add_node("grocery_calculator", build_grocery_node())
    graph.add_node("quality_check", quality_check)
    graph.add_node("approval_gate", build_approval_node(approver, plans))
    graph.add_node("pantry_updater", build_pantry_node(pantry, approver))

    graph.add_edge(START, "context_retriever")
    graph.add_edge("context_retriever", "meal_planner")
    graph.add_edge("meal_planner", "guardrail")

    graph.add_conditional_edges(
        "guardrail",
        route_after_guardrail,
        {
            "grocery_calculator": "grocery_calculator",
            # Route through prepare_revision so the retry counter and exclusions
            # are updated exactly once per loop.
            "meal_planner": "prepare_revision",
        },
    )
    graph.add_edge("prepare_revision", "meal_planner")
    graph.add_edge("grocery_calculator", "quality_check")
    graph.add_edge("quality_check", "approval_gate")

    graph.add_conditional_edges(
        "approval_gate",
        route_after_approval,
        {
            "__end__": END,
            "pantry_updater": "pantry_updater",
            "prepare_revision": "prepare_revision",
            # A swap replans one cook; an edit recalculates the list. Both
            # come back to the gate.
            "meal_planner": "meal_planner",
            "grocery_calculator": "grocery_calculator",
        },
    )
    graph.add_edge("pantry_updater", END)

    return graph.compile(checkpointer=checkpointer or build_memory_checkpointer())


class Orchestrator:
    """Thin façade over the compiled graph.

    Owns the thread id convention (one thread per planning week) so that
    resuming after the approval interrupt targets the right run.
    """

    def __init__(
        self,
        *,
        households: HouseholdRepository,
        recipes: RecipeRepository,
        pantry: PantryRepository,
        calendar: CalendarPort,
        approver: ApprovalPort,
        plans: PlanRepository | None = None,
        llm: LLMPort | None = None,
        checkpointer=None,
    ) -> None:
        self.households = households
        #: The bot's recipe ingestion writes here too.
        self.recipes = recipes
        #: The bot logs cooks here.
        self.plans = plans
        self.graph = build_graph(
            recipes=recipes,
            pantry=pantry,
            calendar=calendar,
            approver=approver,
            plans=plans,
            llm=llm,
            checkpointer=checkpointer,
        )

    @staticmethod
    def thread_id(week_start: date) -> str:
        return f"week-{week_start.isoformat()}"

    def _config(self, week_start: date) -> dict:
        return {"configurable": {"thread_id": self.thread_id(week_start)}}

    def plan_week(self, week_start: date) -> PlanningState:
        """Run until the approval interrupt (or the end, if auto-approved)."""
        state = initial_state(week_start, self.households.load_profile())
        return self.graph.invoke(state, config=self._config(week_start))

    def resume(self, week_start: date, decision) -> PlanningState:
        """Resume a suspended run with the human's decision."""
        from langgraph.types import Command

        return self.graph.invoke(
            Command(resume=decision), config=self._config(week_start)
        )

    def state(self, week_start: date):
        return self.graph.get_state(self._config(week_start))
