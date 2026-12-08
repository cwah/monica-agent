"""Evaluate meal-plan and grocery-list quality across several weeks.

    .venv/bin/python scripts/evaluate.py [weeks] [--notion]

Runs the planner over consecutive weeks and reports the things that are hard to
judge from a single plan: how much the library actually rotates, whether protein
variety survives contact with a small eligible pool, which recipes never get
picked, and where the grocery maths is guessing.

Defaults to the YAML seed so it is fast and hits no network. `--notion` runs the
same evaluation against the live workspace.

This is a measurement tool, not a test - it has no pass/fail. Read it, then
change the weights in graph/nodes/planner.py or the recipe metadata that is
driving a bad outcome.
"""

from __future__ import annotations

import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from monica.graph.orchestrator import Orchestrator
from monica.graph.state import ApprovalDecision
from monica.integrations.memory import (
    InMemoryHouseholdRepository,
    InMemoryPantryRepository,
    InMemoryPlanRepository,
    InMemoryRecipeRepository,
    RecordingApprover,
    StaticCalendar,
)
from monica.models import Protein
from monica.pairing import needs_vegetable_side

WEEKS = int(next((a for a in sys.argv[1:] if a.isdigit()), 8))
USE_NOTION = "--notion" in sys.argv


def next_sunday(d: date) -> date:
    return d + timedelta(days=(6 - d.weekday()) % 7 or 7)


def _review_reason(note: str) -> str:
    if "units could not be merged" in note:
        return "unit conflict the system refused to guess"
    if "counting on" in note:
        return "relies on pantry stock nobody has checked"
    if "still wanted" in note:
        return "staple with no recent purchase on record"
    return "other"


def bar(n: int, total: int, width: int = 24) -> str:
    filled = 0 if total == 0 else round(n / total * width)
    return "#" * filled + "." * (width - filled)


def main() -> int:
    if USE_NOTION:
        from notion_client import Client

        from monica.config import settings
        from monica.integrations.notion.repository import NotionRecipeRepository

        client = Client(auth=settings.notion_token)
        recipes = NotionRecipeRepository(client, settings.notion_recipes_db)
        source = "live Notion"
    else:
        recipes = InMemoryRecipeRepository()
        source = "seed YAML"

    library = {r.id: r for r in recipes.list_recipes()}
    start = next_sunday(date.today())

    # One repository across all weeks, so each week sees what the previous ones
    # cooked. Fresh repositories per week would hide the recency penalty
    # entirely - which is how the "same three recipes forever" bug survived.
    plan_store = InMemoryPlanRepository()
    # The same goes for the pantry, and each week is approved: staple cadences
    # and stock only advance on approval, so evaluating unapproved weeks over a
    # fresh pantry measures the seed's purchase dates rather than the system.
    pantry = InMemoryPantryRepository()

    chosen = Counter()
    sides_used = Counter()
    side_wanted = side_given = 0
    proteins = Counter()
    cuisines = Counter()
    advisories = Counter()
    pool_sizes: list[int] = []
    week_plans: list[tuple[date, list[str]]] = []
    grocery_lines = review_lines = staple_lines = specialty_lines = 0
    #: Lines a recipe put there, and those more than one dish shares - the
    #: planner tries to buy fewer things and use each across the week.
    recipe_lines = shared_lines = 0
    week_proteins: list[set[str]] = []
    keeper_weeks = 0
    exclusion_reasons = Counter()
    review_reasons = Counter()
    concern_codes = Counter()

    print(f"Evaluating {WEEKS} weeks from {start:%b %-d %Y}  (source: {source})")
    print("=" * 74)

    for i in range(WEEKS):
        week = start + timedelta(days=7 * i)
        orch = Orchestrator(
            households=InMemoryHouseholdRepository(),
            recipes=recipes,
            pantry=pantry,
            calendar=StaticCalendar(),
            approver=RecordingApprover(),
            plans=plan_store,
        )
        state = orch.plan_week(week)
        plan, grocery = state["plan"], state["grocery_list"]
        orch.resume(week, ApprovalDecision(approved=True, decided_at=week))

        pool_sizes.append(len(state["candidate_recipes"]))
        ids = plan.recipe_ids
        week_plans.append((week, ids, {s.recipe_id: s.side_recipe_id for s in plan.cook_sessions}))
        sides_used.update(plan.side_ids)
        for session in plan.cook_sessions:
            main = library.get(session.recipe_id)
            if main and needs_vegetable_side(main):
                side_wanted += 1
                side_given += bool(session.side_recipe_id)
        chosen.update(ids)
        for rid in ids:
            r = library.get(rid)
            if r:
                cuisines[r.cuisine.value] += 1
                for p in r.proteins:
                    if p is not Protein.NONE:
                        proteins[p.value] += 1
        for v in plan.violations:
            advisories[v.rule_id] += 1
        grocery_lines += len(grocery.all_lines)
        review_lines += len(grocery.review_needed)
        concern_codes.update(c.code for c in state.get("concerns", []))
        for line in grocery.review_needed:
            review_reasons[_review_reason(line.note)] += 1
        staple_lines += sum(1 for line in grocery.all_lines if line.from_staple_rule)
        bought = [line for line in grocery.all_lines if not line.from_staple_rule]
        recipe_lines += len(bought)
        shared_lines += sum(1 for line in bought if len(line.needed_for) > 1)
        week_proteins.append({
            p.value for rid in ids if rid in library
            for p in library[rid].proteins if p is not Protein.NONE
        })
        specialty_lines += len(grocery.specialty)
        if any(library[r].reheat_quality.suitable_for_leftovers for r in ids if r in library):
            keeper_weeks += 1

        ctx = next(e for e in state["trace"] if e.node == "context_retriever")
        for reason in ctx.detail.get("rejected", {}).values():
            exclusion_reasons[reason.split(" (")[0]] += 1

    # -- rotation --------------------------------------------------------
    slots = sum(len(ids) for _, ids, _ in week_plans)
    print("\nROTATION")
    print(f"  eligible pool      {min(pool_sizes)}-{max(pool_sizes)} of {len(library)} recipes")
    print(f"  distinct recipes   {len(chosen)} used across {slots} cook slots")
    print(f"  repetition         every recipe cooked {slots/max(1,len(chosen)):.1f}x on average")
    never = [r.title for rid, r in library.items() if rid not in chosen and rid not in sides_used]
    print(f"  never chosen       {len(never)} of {len(library)}")
    for t in never[:8]:
        print(f"                       {t}")
    if len(never) > 8:
        print(f"                       ... and {len(never)-8} more")

    print("\n  most used")
    for rid, n in chosen.most_common(5):
        title = library[rid].title if rid in library else rid
        print(f"    {n:>3}x {bar(n, WEEKS)} {title}")

    # -- vegetable sides -------------------------------------------------
    print("\nVEGETABLE SIDES  (beside mains that are all protein)")
    print(f"  mains needing one  {side_wanted} of {slots} cooks")
    print(f"  given one          {side_given} of {side_wanted}")
    for rid, n in sides_used.most_common():
        print(f"    {n:>3}x {bar(n, WEEKS)} {library[rid].title if rid in library else rid}")

    # -- variety ---------------------------------------------------------
    print("\nVARIETY")
    total_p = sum(proteins.values())
    for p, n in proteins.most_common():
        print(f"  protein  {p:<10} {n:>3}  {bar(n, total_p)}  {n/total_p:.0%}")
    streaks = {}
    for p in proteins:
        run = best = 0
        for present in week_proteins:
            run = run + 1 if p in present else 0
            best = max(best, run)
        streaks[p] = best
    if streaks:
        worst = max(streaks, key=streaks.get)
        print(f"\n  longest streak   {worst} in {streaks[worst]} weeks running"
              f" ({', '.join(f'{p} {n}' for p, n in sorted(streaks.items(), key=lambda kv: -kv[1]))})")
    total_c = sum(cuisines.values())
    asian = sum(n for c, n in cuisines.items()
                if c in {"korean","japanese","chinese","thai","vietnamese","indian","asian_other"})
    print(f"\n  asian share      {asian}/{total_c} = {asian/max(1,total_c):.0%} (household prefers Asian)")
    for c, n in cuisines.most_common():
        print(f"  cuisine  {c:<14} {n:>3}  {bar(n, total_c)}")

    # -- why recipes are excluded ---------------------------------------
    print("\nWHY RECIPES ARE EXCLUDED  (per week, summed)")
    for reason, n in exclusion_reasons.most_common():
        print(f"  {n:>3}  {reason}")

    # -- grocery ---------------------------------------------------------
    print("\nGROCERY")
    print(f"  lines / week       {grocery_lines/WEEKS:.1f}")
    print(f"  from staples       {staple_lines/WEEKS:.1f} per week")
    print(f"  for recipes        {recipe_lines/WEEKS:.1f} per week; "
          f"{shared_lines/WEEKS:.1f} of them used by more than one dish")
    print(f"  specialty          {specialty_lines/WEEKS:.1f} per week (stock-up, not Whole Foods)")
    print(f"  needs review       {review_lines} total ({review_lines/max(1,grocery_lines):.0%} of lines)")
    for reason, n in review_reasons.most_common():
        print(f"     {n:>3}  {reason}")

    # -- guardrail -------------------------------------------------------
    print(f"\n  weeks with a dish that keeps   {keeper_weeks}/{WEEKS}")

    print("\nCONCERNS RAISED BEFORE APPROVAL  (quality_check; aim for rare)")
    if not concern_codes:
        print("  none")
    for code, n in concern_codes.most_common():
        print(f"  {n:>3}x {code}  ({n}/{WEEKS} weeks)")

    print("\nGUARDRAIL ADVISORIES")
    for rule, n in advisories.most_common():
        print(f"  {n:>3}x {rule}  ({n/WEEKS:.1f} per week)")

    # -- week by week ----------------------------------------------------
    print("\nWEEK BY WEEK")
    for week, ids, sides in week_plans:
        def name(rid):
            return library[rid].title if rid in library else rid
        titles = [name(r)[:26] + (f" + {name(sides[r])[:14]}" if sides.get(r) else "") for r in ids]
        print(f"  {week:%b %-d}  " + " | ".join(titles))

    print("\n" + "=" * 74)
    if len(chosen) <= 5:
        print("The pool is small enough that the plan is close to forced. Adding recipes")
        print("that are in season and reheat well will do more for quality than tuning weights.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
