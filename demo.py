"""Run the planning graph end to end against the seed data, no network.

    python demo.py [YYYY-MM-DD]

Prints the trace from every node, the plan, and the grocery list. This is the
fastest way to see what the system does.
"""

from __future__ import annotations

import sys
from datetime import date, timedelta

sys.path.insert(0, "src")

from meal_agent.graph.orchestrator import Orchestrator  # noqa: E402
from meal_agent.graph.state import ApprovalDecision  # noqa: E402
from meal_agent.integrations.memory import (  # noqa: E402
    InMemoryHouseholdRepository,
    InMemoryPantryRepository,
    InMemoryPlanRepository,
    InMemoryRecipeRepository,
    RecordingApprover,
    StaticCalendar,
)
from meal_agent.models import BusySlot  # noqa: E402

WEEK = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date(2026, 9, 27)

# A busy Tuesday and a very busy Thursday, to show the planner steering quick
# recipes onto loaded evenings.
calendar = StaticCalendar(
    [
        BusySlot(start=WEEK + timedelta(days=2), title="offsite", minutes=300),
        BusySlot(start=WEEK + timedelta(days=4), title="all-day workshop", minutes=480, all_day=True),
    ]
)

recipes = InMemoryRecipeRepository()
plans = InMemoryPlanRepository()
approver = RecordingApprover()

orch = Orchestrator(
    households=InMemoryHouseholdRepository(),
    recipes=recipes,
    pantry=InMemoryPantryRepository(),
    calendar=calendar,
    approver=approver,
    plans=plans,
)

print("=" * 78)
print(f"PLANNING WEEK OF {WEEK:%A %B %-d, %Y}")
print("=" * 78)

state = orch.plan_week(WEEK)

print("\n--- TRACE " + "-" * 67)
for event in state.get("trace", []):
    print(f"\n[{event.node}] {event.summary}")
    for key, value in event.detail.items():
        if isinstance(value, dict):
            for k, v in value.items():
                print(f"    {k}: {v}")
        elif isinstance(value, list):
            for v in value:
                print(f"    - {v}")

plan = state["plan"]
lookup = {r.id: r for r in state["candidate_recipes"]}

print("\n--- PLAN " + "-" * 68)
print(plan.rationale)
print()
for meal in plan.meals:
    title = lookup[meal.recipe_id].title if meal.recipe_id in lookup else meal.note
    flag = {"cook": "COOK    ", "leftover": "leftover", "flex": "flex    "}[meal.kind.value]
    print(f"  {meal.day:%a %b %-d}  {flag}  {title}")

if plan.violations:
    print("\n--- GUARDRAIL " + "-" * 63)
    for v in plan.violations:
        print(f"  [{v.severity.value:4}] {v.message}")
        if v.suggestion:
            print(f"         -> {v.suggestion}")

grocery = state["grocery_list"]
print("\n--- GROCERY " + "-" * 65)
for order in grocery.orders:
    print(
        f"\n  ORDER {order.index + 1}: place {order.place_on:%a %b %-d}, "
        f"covers {order.covers_start:%b %-d}-{order.covers_end:%b %-d} "
        f"({order.days_covered} days)"
    )
    for category, lines in order.by_category().items():
        print(f"    {category.value}")
        for line in lines:
            suffix = ""
            if line.needed_for:
                suffix = f"   <- {', '.join(line.needed_for)}"
            elif line.from_staple_rule:
                suffix = "   <- recurring staple"
            print(f"      {line.render()}{suffix}")

if grocery.excluded:
    print("\n  EXCLUDED")
    for reason in grocery.excluded:
        print(f"      {reason}")

print("\n--- APPROVAL " + "-" * 64)
print(f"  approval requested: {len(approver.requests)}")
print(f"  plan status: {plan.status.value}")

resumed = orch.resume(WEEK, ApprovalDecision(approved=True, decided_at=date.today()))
print(f"  after approval: {resumed['plan'].status.value} / run status {resumed.get('status')}")
