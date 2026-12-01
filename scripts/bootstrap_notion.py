"""Create the four Notion databases Monica reads and writes.

    .venv/bin/python scripts/bootstrap_notion.py <parent_page_id>

Run once. It prints the database ids to paste into `.env`.

Why a script rather than clicking through Notion: the property *names* and the
select *options* have to match `integrations/notion/mappers.py` exactly, and the
options here are generated from the enums themselves - so a new Protein or
Vessel can never silently miss its Notion option.

Note on the 2025-09 API: `databases.create` ignores a `properties` argument
without erroring - the schema belongs to the database's *data source*. So this
creates the database, then applies the schema with `data_sources.update`, and
verifies the property count afterwards rather than trusting the call.

Prerequisites:
  1. Create an internal integration at https://www.notion.so/my-integrations
  2. Put its secret in .env as MONICA_NOTION_TOKEN (never paste it in chat)
  3. Open the Notion page you want the databases under, and share it with the
     integration (... menu -> Connections -> your integration). Without this the
     API returns 404 for a page that plainly exists.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from notion_client import Client
from notion_client.errors import APIResponseError

from monica.config import settings
from monica.integrations.notion.schema import ENV_KEY, SCHEMAS

ICON = {"Recipes": "\N{FORK AND KNIFE}", "Pantry": "\N{CANNED FOOD}",
        "Meal Plans": "\N{SPIRAL CALENDAR PAD}", "Grocery List": "\N{MEMO}"}


def existing(client: Client, parent: str) -> dict[str, str]:
    """Databases already under the parent, so re-running is safe."""
    found: dict[str, str] = {}
    try:
        for block in client.blocks.children.list(block_id=parent).get("results", []):
            if block.get("type") == "child_database":
                found[block["child_database"]["title"]] = block["id"]
    except APIResponseError:
        pass
    return found


def apply_schema(client: Client, database_id: str, props: dict) -> int:
    """Put the schema on the database's data source, then read back the count.

    `initial_data_source` on create should suffice, but older API versions drop
    it silently, so this reconciles and returns what actually landed.
    """
    sources = client.databases.retrieve(database_id=database_id).get("data_sources") or []
    if not sources:
        return 0
    ds = sources[0]["id"]
    current = client.data_sources.retrieve(data_source_id=ds).get("properties") or {}
    missing = {k: v for k, v in props.items() if k not in current}
    if missing:
        client.data_sources.update(data_source_id=ds, properties=missing)
    return len(client.data_sources.retrieve(data_source_id=ds).get("properties") or {})


def main() -> int:
    if not settings.notion_token:
        print("MONICA_NOTION_TOKEN is not set. Put it in .env first.", file=sys.stderr)
        return 1
    if len(sys.argv) < 2:
        print(__doc__)
        print("error: pass the parent page id as the first argument", file=sys.stderr)
        return 1

    parent = sys.argv[1].strip().replace("-", "")
    client = Client(auth=settings.notion_token)

    try:
        page = client.pages.retrieve(page_id=parent)
    except APIResponseError as exc:
        print(f"\nCannot read page {parent}: {exc}", file=sys.stderr)
        print(
            "\nIf this says 'Could not find page', the page exists but is not shared\n"
            "with the integration. Open it in Notion -> ... -> Connections -> add it.",
            file=sys.stderr,
        )
        return 1

    title = "".join(
        t.get("plain_text", "")
        for prop in page.get("properties", {}).values()
        if prop.get("type") == "title"
        for t in prop.get("title", [])
    )
    print(f"Parent page: {title or parent}\n")

    already = existing(client, parent)
    results: dict[str, str] = {}

    for name, props in SCHEMAS.items():
        if name in already:
            results[name] = already[name]
            applied = apply_schema(client, already[name], props)
            print(f"  = {name:<14} already exists  {already[name]}  ({applied} properties)")
            continue
        db = client.databases.create(
            parent={"type": "page_id", "page_id": parent},
            title=[{"type": "text", "text": {"content": name}}],
            icon={"type": "emoji", "emoji": ICON[name]},
            initial_data_source={"properties": props},
        )
        results[name] = db["id"]
        applied = apply_schema(client, db["id"], props)
        flag = "" if applied >= len(props) else f"  !! only {applied} applied"
        print(f"  + {name:<14} created         {db['id']}  ({applied} properties){flag}")

    print("\nAdd these to .env:\n")
    for name, db_id in results.items():
        print(f"{ENV_KEY[name]}={db_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
