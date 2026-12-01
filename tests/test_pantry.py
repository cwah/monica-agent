"""The pantry as a running account rather than a photograph.

Approving a plan records what it implies - staples bought, stock used - and the
grocery list says when it is relying on stock nobody has checked. Each test
builds the plan it is about rather than taking whatever the planner picks, so
none of them stops testing anything when scoring or the library changes.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from monica.graph.nodes.grocery import build_grocery_node
from monica.graph.nodes.pantry import build_pantry_node
from monica.graph.orchestrator import Orchestrator
from monica.graph.state import ApprovalDecision, initial_state
from monica.integrations.memory import (
    InMemoryHouseholdRepository,
    InMemoryPantryRepository,
    InMemoryPlanRepository,
    InMemoryRecipeRepository,
    RecordingApprover,
    StaticCalendar,
)
from monica.integrations.notion.repository import NotionPantryRepository
from monica.models import (
    CookSession,
    GroceryCategory,
    MealPlan,
    PantryItem,
    PantrySnapshot,
    Quantity,
    StapleRule,
    StorageLocation,
    Unit,
)
from monica.seed import loader
from tests.test_notion_repository import FakeNotion

WEEK = date(2026, 11, 29)
#: 1.5 lb of chicken thighs, so 3 lb at the usual double batch.
CHICKEN_RECIPE = "sheet-pan-chicken-potatoes-arugula"


def chicken(amount: float = 10, *, verified_on: date | None = WEEK, **kw) -> PantryItem:
    return PantryItem(
        name="chicken thighs",
        quantity=Quantity.of(amount, Unit.POUND),
        category=GroceryCategory.MEAT,
        location=StorageLocation.FREEZER,
        verified_on=verified_on,
        **kw,
    )


def plan_and_shop(snapshot: PantrySnapshot, week: date = WEEK) -> dict:
    """Grocery state for one cook of the chicken recipe."""
    recipes = {r.id: r for r in loader.load_recipes()}
    plan = MealPlan(
        week_start=week,
        cook_sessions=[CookSession(day=week, recipe_id=CHICKEN_RECIPE, covers=[week])],
    )
    plan.rebuild_meals()
    state = initial_state(week, loader.load_household())
    state.update(plan=plan, pantry=snapshot, candidate_recipes=list(recipes.values()))
    state["grocery_list"] = build_grocery_node()(state)["grocery_list"]
    return state


def chicken_lines(state: dict) -> list:
    return [line for line in state["grocery_list"].all_lines if line.name == "chicken thighs"]


def snapshot(*items: PantryItem, staples: list[StapleRule] | None = None) -> PantrySnapshot:
    return PantrySnapshot(captured_at=WEEK, items=list(items), staples=staples or [])


# -- what the list relies on ------------------------------------------------


def test_draw_is_what_the_week_uses_not_everything_on_hand():
    state = plan_and_shop(snapshot(chicken(10)))
    assert not chicken_lines(state)
    [draw] = state["grocery_list"].pantry_draws
    assert draw.quantity == Quantity.of(3, Unit.POUND)


def test_verified_stock_is_trusted_quietly():
    state = plan_and_shop(snapshot(chicken(10)))
    assert any("chicken thighs - fully covered" in e for e in state["grocery_list"].excluded)
    assert not state["grocery_list"].review_needed


def test_unverified_stock_stays_on_the_list_for_a_human():
    """Silently dropping the line is how a dinner fails at 6pm."""
    state = plan_and_shop(snapshot(chicken(10, verified_on=None)))
    [line] = chicken_lines(state)
    assert line.needs_review
    assert line.quantity == Quantity.of(3, Unit.POUND), "the amount to buy if it is not there"
    assert "never checked" in line.note and "buy only if" in line.note
    assert state["grocery_list"].pantry_draws, "the draw is still recorded"


def test_stock_checked_long_ago_counts_as_unverified():
    long_ago = WEEK - timedelta(days=loader.load_household().pantry_verify_days + 1)
    [line] = chicken_lines(plan_and_shop(snapshot(chicken(10, verified_on=long_ago))))
    assert line.needs_review and "last checked" in line.note


def test_partly_covered_unverified_stock_says_what_it_counted_on():
    [line] = chicken_lines(plan_and_shop(snapshot(chicken(2, verified_on=None))))
    assert line.quantity == Quantity.of(1, Unit.POUND)
    assert line.needs_review and "counting on 2 lb" in line.note


def test_expired_stock_is_not_counted():
    expired = chicken(10, expires_on=WEEK - timedelta(days=1))
    state = plan_and_shop(snapshot(expired))
    [line] = chicken_lines(state)
    assert line.quantity == Quantity.of(3, Unit.POUND)
    assert not state["grocery_list"].pantry_draws


# -- what approval records ----------------------------------------------------


def test_approval_draws_the_pantry_down():
    repo = InMemoryPantryRepository(snapshot(chicken(10)))
    build_pantry_node(repo)(plan_and_shop(repo.snapshot(WEEK)))
    item = repo.snapshot(WEEK).item("chicken thighs")
    assert item.quantity == Quantity.of(7, Unit.POUND)
    assert item.verified_on == WEEK, "arithmetic is not a check; the date is untouched"


def test_approving_the_same_week_twice_draws_once():
    repo = InMemoryPantryRepository(snapshot(chicken(10)))
    node = build_pantry_node(repo)
    node(plan_and_shop(repo.snapshot(WEEK)))
    node(plan_and_shop(snapshot(chicken(10))))
    assert repo.snapshot(WEEK).item("chicken thighs").quantity == Quantity.of(7, Unit.POUND)


def test_a_later_week_draws_again():
    repo = InMemoryPantryRepository(snapshot(chicken(10)))
    node = build_pantry_node(repo)
    node(plan_and_shop(repo.snapshot(WEEK)))
    later = WEEK + timedelta(days=7)
    node(plan_and_shop(repo.snapshot(later), later))
    assert repo.snapshot(later).item("chicken thighs").quantity == Quantity.of(4, Unit.POUND)


def weekly_and_slow() -> list[StapleRule]:
    return [
        StapleRule(name="Weekly", product="weekly", cadence_days=7, last_purchased=WEEK - timedelta(days=7)),
        StapleRule(name="Slow", product="slow", cadence_days=21, last_purchased=WEEK - timedelta(days=21)),
    ]


def orchestrator(repo: InMemoryPantryRepository, approver=None) -> Orchestrator:
    return Orchestrator(
        households=InMemoryHouseholdRepository(),
        recipes=InMemoryRecipeRepository(),
        pantry=repo,
        calendar=StaticCalendar(),
        approver=approver or RecordingApprover(),
        plans=InMemoryPlanRepository(),
    )


def staple_names(state: dict) -> set[str]:
    return {line.name for line in state["grocery_list"].all_lines if line.from_staple_rule}


def test_approval_records_staples_so_cadence_holds():
    """Before this, every staple was due every week whatever its cadence."""
    repo = InMemoryPantryRepository(snapshot(staples=weekly_and_slow()))
    orch = orchestrator(repo)
    assert staple_names(orch.plan_week(WEEK)) == {"Weekly", "Slow"}
    orch.resume(WEEK, ApprovalDecision(approved=True))

    later = WEEK + timedelta(days=7)
    orch = orchestrator(repo)
    assert staple_names(orch.plan_week(later)) == {"Weekly"}


def test_rejection_leaves_the_pantry_alone():
    repo = InMemoryPantryRepository(snapshot(staples=weekly_and_slow()))
    orch = orchestrator(repo)
    first = orch.plan_week(WEEK)
    orch.resume(
        WEEK, ApprovalDecision(approved=False, rejected_recipe_ids=first["plan"].recipe_ids[:1])
    )
    slow = next(s for s in repo.snapshot(WEEK).staples if s.name == "Slow")
    assert slow.last_purchased == WEEK - timedelta(days=21)


def test_purchase_date_never_moves_backwards():
    repo = InMemoryPantryRepository(snapshot(staples=weekly_and_slow()))
    repo.mark_purchased("Weekly", WEEK + timedelta(days=7))
    repo.mark_purchased("Weekly", WEEK)
    weekly = next(s for s in repo.snapshot(WEEK).staples if s.name == "Weekly")
    assert weekly.last_purchased == WEEK + timedelta(days=7)


def test_stale_staple_is_flagged_rather_than_bought_on_autopilot():
    staples = [
        StapleRule(name="Recent", product="r", cadence_days=7, last_purchased=WEEK - timedelta(days=7)),
        StapleRule(name="Forgotten", product="f", cadence_days=7, last_purchased=WEEK - timedelta(days=60)),
        StapleRule(name="Unrecorded", product="u", cadence_days=21),
    ]
    lines = {
        line.name: line
        for line in plan_and_shop(snapshot(staples=staples))["grocery_list"].all_lines
        if line.from_staple_rule
    }
    assert not lines["Recent"].needs_review
    assert lines["Forgotten"].needs_review and "still wanted" in lines["Forgotten"].note
    assert lines["Unrecorded"].needs_review and "no purchase on record" in lines["Unrecorded"].note


class BrokenPantry(InMemoryPantryRepository):
    def record_use(self, *args, **kwargs):
        raise RuntimeError("Notion timed out")


def test_a_failed_pantry_write_is_reported_not_raised():
    """The human has already approved; a write failure must not unwind that."""
    repo = BrokenPantry(snapshot(chicken(10)))
    approver = RecordingApprover()
    out = build_pantry_node(repo, approver)(plan_and_shop(repo.snapshot(WEEK)))
    assert out["errors"] and "Notion timed out" in out["errors"][0]
    assert approver.notifications and "check these by hand" in approver.notifications[0]


# -- Notion -----------------------------------------------------------------


def pantry_row(client: FakeNotion, name: str, **props) -> str:
    properties = {"Name": {"title": [{"text": {"content": name}}]}, **props}
    return client.pages.create(parent={"data_source_id": "ds-pantry-db"}, properties=properties)["id"]


@pytest.fixture
def notion_pantry():
    client = FakeNotion()
    pantry_row(
        client,
        "chicken thighs",
        Quantity={"number": 10},
        Unit={"select": {"name": "lb"}},
        Recurring={"checkbox": False},
        **{"Verified On": {"date": {"start": WEEK.isoformat()}}},
    )
    return NotionPantryRepository(client, "pantry-db")


def test_notion_pantry_reads_past_the_first_page():
    client = FakeNotion()
    client.page_size_cap = 2
    for i in range(5):
        pantry_row(client, f"item {i}", Recurring={"checkbox": False})
    assert len(NotionPantryRepository(client, "pantry-db").snapshot(WEEK).items) == 5


def test_notion_record_use_draws_once_per_week(notion_pantry):
    repo = notion_pantry
    assert repo.record_use("chicken thighs", Quantity.of(3, Unit.POUND), week_start=WEEK)
    assert not repo.record_use("chicken thighs", Quantity.of(3, Unit.POUND), week_start=WEEK)
    item = repo.snapshot(WEEK).item("chicken thighs")
    assert item.quantity == Quantity.of(7, Unit.POUND)
    assert item.used_for_week == WEEK
    assert item.verified_on == WEEK


def test_notion_record_use_refuses_to_mix_count_and_mass(notion_pantry):
    assert not notion_pantry.record_use("chicken thighs", Quantity.of(2, Unit.COUNT), week_start=WEEK)


def test_notion_purchase_date_never_moves_backwards():
    client = FakeNotion()
    later = (WEEK + timedelta(days=7)).isoformat()
    pantry_row(
        client, "Eggs", Recurring={"checkbox": True}, **{"Last Purchased": {"date": {"start": later}}}
    )
    repo = NotionPantryRepository(client, "pantry-db")
    repo.mark_purchased("Eggs", WEEK)
    [eggs] = repo.snapshot(WEEK).staples
    assert eggs.last_purchased.isoformat() == later
