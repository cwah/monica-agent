"""Collect the comments left in Notion and show what needs acting on.

    .venv/bin/python scripts/review_feedback.py [--all] [--ack "message"]

Default scans Recipes and Meal Plans. `--all` adds Pantry and Grocery List,
which is slower - Notion has no comment search, so this is one request per row.

`--ack` replies to every actionable thread with that message, which marks them
as picked up. Use it once you have actually acted on them, not before.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from notion_client import Client  # noqa: E402

from monica.config import settings  # noqa: E402
from monica.integrations.notion.feedback import NotionFeedbackRepository  # noqa: E402
from monica.models.feedback import FeedbackScope  # noqa: E402


def main() -> int:
    if not settings.has_notion:
        print("Notion is not configured. Set MONICA_NOTION_TOKEN in .env.", file=sys.stderr)
        return 1

    ack = None
    if "--ack" in sys.argv:
        i = sys.argv.index("--ack")
        ack = sys.argv[i + 1] if i + 1 < len(sys.argv) else "Picked up."

    repo = NotionFeedbackRepository(
        Client(auth=settings.notion_token),
        databases={
            FeedbackScope.RECIPE: settings.notion_recipes_db,
            FeedbackScope.PLAN: settings.notion_plans_db,
            FeedbackScope.PANTRY: settings.notion_pantry_db,
            FeedbackScope.GROCERY: settings.notion_grocery_db,
        },
    )

    scopes = (
        [FeedbackScope.RECIPE, FeedbackScope.PLAN, FeedbackScope.PANTRY, FeedbackScope.GROCERY]
        if "--all" in sys.argv
        else None
    )

    print("Scanning Notion comments...")
    batch = repo.collect(scopes)
    actionable = batch.actionable

    print(f"{batch.pages_scanned} pages scanned, {len(batch.items)} comments, "
          f"{len(actionable)} need acting on\n")

    if not actionable:
        answered = len([f for f in batch.items if f.answered])
        print("Nothing outstanding." + (f" ({answered} already picked up)" if answered else ""))
        return 0

    for scope, items in batch.by_scope().items():
        print(f"--- {scope.value.upper()} " + "-" * (60 - len(scope.value)))
        for f in items:
            when = f.created_at.strftime("%b %-d") if f.created_at else "?"
            print(f"  {when}  {f.target_name}")
            for line in f.text.splitlines():
                print(f"          {line}")
            print()

    if ack:
        print(f"Replying to {len({f.discussion_id for f in actionable})} threads...")
        done = set()
        for f in actionable:
            if f.discussion_id in done:
                continue
            if repo.reply(f.discussion_id, ack):
                done.add(f.discussion_id)
        print(f"Acknowledged {len(done)}.")
    else:
        print("Re-run with --ack \"message\" once these are handled, to mark them picked up.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
