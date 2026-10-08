"""Confirm a meal was actually cooked, and say how it went.

    .venv/bin/python scripts/log_cook.py --list
    .venv/bin/python scripts/log_cook.py japchae
    .venv/bin/python scripts/log_cook.py japchae --rating 4 --note "Too salty, halve the soy."

Planned and cooked are different facts. The planner reads *plans* to avoid
proposing the same week twice, which is the right signal for rotation - but only
you can say a meal actually happened. Until this is run, `times_cooked` is just
whatever NYT Cooking reported once, and never changes again.

What it does:
  - increments Times Cooked on the recipe
  - records the recipe on the week's plan page, so cooked and merely planned
    stay distinguishable
  - with --rating, sets your rating
  - with --note, leaves it as a Notion comment, which feeds the same review
    queue as any other feedback (scripts/review_feedback.py)
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from notion_client import Client  # noqa: E402

from monica.config import settings  # noqa: E402
from monica.integrations.notion.repository import (  # noqa: E402
    NotionPlanRepository,
    NotionRecipeRepository,
)


def arg_after(flag: str) -> str | None:
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def this_week(today: date | None = None) -> date:
    """The Sunday on or before today."""
    today = today or date.today()
    return today - timedelta(days=(today.weekday() + 1) % 7)


def main() -> int:
    if not settings.has_notion or not settings.notion_plans_db:
        print("Notion is not fully configured (need token + plans db).", file=sys.stderr)
        return 1

    client = Client(auth=settings.notion_token)
    recipes = NotionRecipeRepository(client, settings.notion_recipes_db)
    plans = NotionPlanRepository(client, settings.notion_plans_db, settings.notion_grocery_db)

    week = date.fromisoformat(arg_after("--week")) if arg_after("--week") else this_week()
    history = plans.recent_cooks(week + timedelta(days=7), 7)
    planned = [rid for _, rid in history]
    already = plans.cooked_this_week(week)

    if "--list" in sys.argv or not [a for a in sys.argv[1:] if not a.startswith("--")]:
        print(f"Week of {week:%b %-d}\n")
        if not planned:
            print("  Nothing planned for this week. Run demo.py or the planner first.")
            return 0
        for rid in planned:
            recipe = recipes.get_recipe(rid)
            title = recipe.title if recipe else rid
            mark = "cooked" if rid in already else "      "
            count = f"(cooked {recipe.times_cooked}x)" if recipe else ""
            print(f"  [{mark}] {title:<48} {count}")
        print("\nConfirm one with:  log_cook.py <part of the name> [--rating N] [--note \"...\"]")
        return 0

    query = [a for a in sys.argv[1:] if not a.startswith("--")]
    skip = {arg_after("--week"), arg_after("--rating"), arg_after("--note")}
    query = [a for a in query if a not in skip]
    if not query:
        print("Name the recipe, or use --list.", file=sys.stderr)
        return 1
    needle = " ".join(query).lower()

    candidates = [r for r in recipes.list_recipes() if needle in r.id or needle in r.title.lower()]
    if not candidates:
        print(f"No recipe matching {needle!r}.", file=sys.stderr)
        return 1
    if len(candidates) > 1:
        print(f"{needle!r} matches several - be more specific:", file=sys.stderr)
        for r in candidates:
            print(f"  {r.id}  {r.title}", file=sys.stderr)
        return 1

    recipe = candidates[0]
    rating = int(arg_after("--rating")) if arg_after("--rating") else None
    note = arg_after("--note")

    updated = recipes.record_cook(recipe.id, rating=rating)
    print(f"{recipe.title}")
    print(f"  cooked {recipe.times_cooked} -> {updated.times_cooked if updated else '?'}")
    if rating is not None:
        print(f"  rating set to {rating}")

    try:
        plans.confirm_cook(week, recipe.id)
        print(f"  recorded on the plan for the week of {week:%b %-d}")
    except LookupError as exc:
        print(f"  ! {exc} - the count still went up, but the week was not marked")

    if note and recipe.notion_page_id:
        client.comments.create(
            parent={"page_id": recipe.notion_page_id},
            rich_text=[{"type": "text", "text": {"content": note}}],
        )
        print(f"  note left as a comment - it will show up in review_feedback.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
