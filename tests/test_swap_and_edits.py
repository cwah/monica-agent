"""Swapping one cook, and editing the grocery list, while a plan waits for approval.

Both come back to the approval gate rather than ending the run, and neither
uses up the guardrail's revision budget. Assertions are about structure - the
other cooks did not move, the edit survived - never about which recipe the
planner happened to choose.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from monica.graph.nodes.grocery import apply_edits, find_lines
from monica.graph.nodes.planner import _swap
from monica.graph.state import ApprovalDecision, SwapRequest
from monica.ingestion.normalize import parse_ingredient_line
from monica.models import (
    CookSession,
    DayLoad,
    EditAction,
    GroceryEdit,
    GroceryLine,
    GroceryList,
    Ingredient,
    MealPlan,
    OrderWindow,
    PlanStatus,
    Protein,
    Recipe,
)
from monica.seed import loader
from tests.test_graph import WEEK, make_orchestrator


def _cooks(plan):
    return {s.day: s.recipe_id for s in plan.cook_sessions}


def _swap_decision(day=None, recipe_id=None):
    return ApprovalDecision(approved=False, decided_at=WEEK, swap=SwapRequest(day=day, recipe_id=recipe_id))


def _waiting(orch):
    return "approval_gate" in (orch.state(WEEK).next or ())


# -- swap through the graph --------------------------------------------------


def test_swapping_a_day_changes_that_cook_only():
    orch = make_orchestrator()
    before = orch.plan_week(WEEK)["plan"]
    day = before.cook_sessions[1].day
    old = before.cook_sessions[1].recipe_id

    after = orch.resume(WEEK, _swap_decision(day=day))

    cooks = _cooks(after["plan"])
    assert cooks[day] != old
    assert old not in after["plan"].recipe_ids
    assert {d: r for d, r in cooks.items() if d != day} == {
        d: r for d, r in _cooks(before).items() if d != day
    }
    assert after["swap_note"].startswith(f"Swapped {day:%A}")
    assert _waiting(orch), "a swap comes back for approval; it is not a decision"


def test_a_leftover_night_swaps_the_cook_that_made_it():
    orch = make_orchestrator()
    before = orch.plan_week(WEEK)["plan"]
    session = next(s for s in before.cook_sessions if s.leftover_days)

    after = orch.resume(WEEK, _swap_decision(day=session.leftover_days[0]))
    assert _cooks(after["plan"])[session.day] != session.recipe_id


def test_the_human_can_name_the_replacement():
    orch = make_orchestrator()
    first = orch.plan_week(WEEK)
    unused = next(r for r in first["candidate_recipes"] if r.id not in first["plan"].recipe_ids)
    day = first["plan"].cook_sessions[0].day

    after = orch.resume(WEEK, _swap_decision(day=day, recipe_id=unused.id))
    assert _cooks(after["plan"])[day] == unused.id


def test_an_ineligible_replacement_is_refused_and_the_cook_stays():
    orch = make_orchestrator()
    before = orch.plan_week(WEEK)["plan"]
    day = before.cook_sessions[0].day

    after = orch.resume(WEEK, _swap_decision(day=day, recipe_id="no-such-recipe"))
    assert _cooks(after["plan"]) == _cooks(before)
    assert "stays" in after["swap_note"]


def test_a_day_with_no_cook_says_so():
    orch = make_orchestrator()
    before = orch.plan_week(WEEK)["plan"]
    empty = next(d for d in before.week_days if before.session_for(d) is None)

    after = orch.resume(WEEK, _swap_decision(day=empty))
    assert _cooks(after["plan"]) == _cooks(before)
    assert "nothing was swapped" in after["swap_note"]


def test_swaps_do_not_use_up_the_revision_budget():
    """Three rejections end a run; swaps are each a human's tap and must not."""
    orch = make_orchestrator()
    plan = orch.plan_week(WEEK)["plan"]
    for _ in range(5):
        state = orch.resume(WEEK, _swap_decision(day=plan.cook_sessions[0].day))
        assert _waiting(orch)
        plan = state["plan"]
    approved = orch.resume(WEEK, ApprovalDecision(approved=True, decided_at=WEEK))
    assert approved["plan"].status is PlanStatus.APPROVED


def test_swap_state_survives_a_checkpoint_round_trip():
    orch = make_orchestrator()
    plan = orch.plan_week(WEEK)["plan"]
    orch.resume(WEEK, _swap_decision(day=plan.cook_sessions[0].day))
    values = orch.state(WEEK).values
    assert isinstance(values["swap_request"], SwapRequest)


# -- Monica picks which cook -------------------------------------------------


def _dish(rid, protein, minutes=30):
    return Recipe(
        id=rid, title=rid.title(), servings=4, total_minutes=minutes, proteins=[protein],
        ingredients=[Ingredient(raw_text="lemon", name="lemon")],
    )


def test_without_a_day_monica_swaps_the_cook_that_fits_worst():
    """B was cooked two days ago, so it carries the recency penalty and A and C
    do not - B is the one to go, and D, the only unused dish, replaces it."""
    a, b, c, d = (_dish("a", Protein.FISH), _dish("b", Protein.PORK),
                  _dish("c", Protein.LEGUME), _dish("d", Protein.EGG))
    days = [WEEK + timedelta(days=n) for n in (0, 2, 4)]
    plan = MealPlan(week_start=WEEK, cook_sessions=[
        CookSession(day=day, recipe_id=r.id, covers=[day]) for day, r in zip(days, (a, b, c), strict=True)
    ])
    state = {
        "week_start": WEEK, "household": loader.load_household(), "plan": plan,
        "candidate_recipes": [a, b, c, d], "side_recipes": [],
        "cook_history": [(WEEK - timedelta(days=2), "b")],
        "day_loads": [DayLoad(day=day) for day in days],
    }
    out = _swap(state, SwapRequest(), plan, None)
    assert _cooks(out["plan"]) == {days[0]: "a", days[1]: "d", days[2]: "c"}
    assert "fit the week worst" in out["swap_note"]
    assert "cooked recently" in out["swap_note"]
    assert out["swap_request"].day == days[1], "a guardrail retry must swap the same cook"


# -- grocery edits -----------------------------------------------------------


def _qty(text):
    return parse_ingredient_line(f"{text} thing").quantity


def _list():
    week = date(2026, 12, 13)
    first = OrderWindow(index=0, place_on=week, covers_start=week, covers_end=week + timedelta(days=2))
    second = OrderWindow(index=1, place_on=week + timedelta(days=3),
                         covers_start=week + timedelta(days=3), covers_end=week + timedelta(days=6))
    first.lines = [
        GroceryLine(name="cilantro", quantity=_qty("1 bunch"), needed_for=["Tacos"]),
        GroceryLine(name="chicken thighs", quantity=_qty("2 lb"), needed_for=["Tacos"]),
    ]
    second.lines = [
        GroceryLine(name="chicken breasts", quantity=_qty("1 lb"), needed_for=["Salad"]),
        GroceryLine(name="jasmine rice", quantity=_qty("2 cup"), needed_for=["Curry"]),
    ]
    return GroceryList(week_start=week, orders=[first, second])


def _edit(action, name, qty=None, order=None):
    return GroceryEdit(action=action, name=name, quantity=_qty(qty) if qty else None, order=order)


def test_an_added_item_goes_on_the_first_order_unless_told_otherwise():
    grocery = _list()
    apply_edits(grocery, [_edit(EditAction.ADD, "lemons", "2"),
                          _edit(EditAction.ADD, "limes", "3", order=1)])
    assert any(line.name == "lemons" and line.note == "added by you" for line in grocery.orders[0].lines)
    assert any(line.name == "limes" for line in grocery.orders[1].lines)


def test_adding_more_of_something_already_listed_adds_to_it():
    grocery = _list()
    apply_edits(grocery, [_edit(EditAction.ADD, "chicken thighs", "1 lb")])
    (line,) = find_lines(grocery, "chicken thighs")
    assert line.quantity.humanized() == _qty("3 lb").humanized()


def test_have_takes_it_off_and_says_it_is_assumed_in_the_pantry():
    grocery = _list()
    apply_edits(grocery, [_edit(EditAction.HAVE, "rice")])
    assert not find_lines(grocery, "jasmine rice")
    assert "jasmine rice - you have it; assumed in the pantry" in grocery.excluded


def test_set_changes_the_amount_and_clears_the_review_flag():
    grocery = _list()
    grocery.orders[0].lines[0].needs_review = True
    apply_edits(grocery, [_edit(EditAction.SET, "cilantro", "2 bunch")])
    (line,) = find_lines(grocery, "cilantro")
    assert line.quantity.humanized() == _qty("2 bunch").humanized()
    assert not line.needs_review


def test_an_ambiguous_name_matches_nothing_rather_than_the_wrong_line():
    grocery = _list()
    unapplied = apply_edits(grocery, [_edit(EditAction.REMOVE, "chicken")])
    assert len(grocery.all_lines) == 4
    assert unapplied == ["Remove chicken"]


def test_edits_go_back_for_approval_and_survive_a_swap():
    orch = make_orchestrator()
    first = orch.plan_week(WEEK)
    target = first["grocery_list"].all_lines[0].name

    edits = [_edit(EditAction.ADD, "lemons", "2"), _edit(EditAction.HAVE, target)]
    edited = orch.resume(WEEK, ApprovalDecision(approved=False, decided_at=WEEK, grocery_edits=edits))
    assert _waiting(orch)
    assert _cooks(edited["plan"]) == _cooks(first["plan"]), "an edit does not replan"
    names = {line.name for line in edited["grocery_list"].all_lines}
    assert "lemons" in names and target not in names

    swapped = orch.resume(WEEK, _swap_decision(day=first["plan"].cook_sessions[-1].day))
    names = {line.name for line in swapped["grocery_list"].all_lines}
    assert "lemons" in names, "a recalculated list must keep the human's edits"
    assert len(swapped["grocery_edits"]) == 2


@pytest.mark.parametrize("approved", [True, False])
def test_a_verdict_clears_the_swap(approved):
    orch = make_orchestrator()
    plan = orch.plan_week(WEEK)["plan"]
    orch.resume(WEEK, _swap_decision(day=plan.cook_sessions[0].day))
    final = orch.resume(WEEK, ApprovalDecision(approved=approved, decided_at=WEEK))
    assert final.get("swap_request") is None
