"""Notion write idempotency, against a fake client.

Replanning a week must not accumulate copies. Exercised with a fake rather than
the live workspace so it runs offline and writes no real data - the bug this
guards against was found only after three real runs left two plan pages and 66
grocery rows behind.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from monica.integrations.notion.repository import NotionPlanRepository
from monica.models import (
    CookSession,
    GroceryCategory,
    GroceryLine,
    GroceryList,
    MealPlan,
    OrderWindow,
    Quantity,
    Unit,
)

WEEK = date(2026, 10, 4)


class FakeNotion:
    """Enough of the Notion client for the plan repository.

    Archiving is a soft delete here as it is in Notion: the page stays in the
    store with archived=True and is filtered out of queries. A fake that removed
    the row outright would hide the difference.
    """

    def __init__(self) -> None:
        self.store: dict[str, dict] = {}
        self.blocks_by_page: dict[str, list[dict]] = {}
        self.counter = 0
        self.databases = _Databases()
        self.data_sources = _DataSources(self)
        self.pages = _Pages(self)
        self.blocks = _Blocks(self)

    def live(self, data_source_id: str) -> list[dict]:
        return [
            p for p in self.store.values()
            if p["_ds"] == data_source_id and not p["archived"]
        ]


class _Databases:
    def retrieve(self, database_id):
        return {"data_sources": [{"id": f"ds-{database_id}", "name": "source"}]}


class _DataSources:
    def __init__(self, parent):
        self._p = parent

    def query(self, data_source_id, filter=None, page_size=100, start_cursor=None):
        rows = self._p.live(data_source_id)
        if filter:
            prop, want = filter["property"], filter["date"]["equals"]
            rows = [
                r for r in rows
                if ((r["properties"].get(prop) or {}).get("date") or {}).get("start") == want
            ]
        return {"results": rows, "has_more": False, "next_cursor": None}


class _Pages:
    def __init__(self, parent):
        self._p = parent

    def create(self, parent, properties, children=None, **kw):
        self._p.counter += 1
        pid = f"page-{self._p.counter}"
        self._p.store[pid] = {
            "id": pid,
            "_ds": parent["data_source_id"],
            "properties": dict(properties),
            "archived": False,
        }
        self._p.blocks_by_page[pid] = list(children or [])
        return self._p.store[pid]

    def update(self, page_id, properties=None, archived=None, **kw):
        page = self._p.store[page_id]
        if properties:
            page["properties"].update(properties)
        if archived is not None:
            page["archived"] = archived
        return page


class _Blocks:
    def __init__(self, parent):
        self._p = parent
        self.children = _Children(parent)

    def delete(self, block_id):
        page_id, _, idx = block_id.rpartition("#")
        blocks = self._p.blocks_by_page.get(page_id, [])
        i = int(idx)
        if 0 <= i < len(blocks):
            blocks[i] = {"type": "__deleted__"}
        return {}


class _Children:
    def __init__(self, parent):
        self._p = parent

    def list(self, block_id, **kw):
        blocks = self._p.blocks_by_page.get(block_id, [])
        return {"results": [{**b, "id": f"{block_id}#{i}"} for i, b in enumerate(blocks)]}

    def append(self, block_id, children):
        self._p.blocks_by_page.setdefault(block_id, []).extend(children)
        return {}


@pytest.fixture
def wired():
    client = FakeNotion()
    repo = NotionPlanRepository(client, "plans-db", "grocery-db")
    return repo, client, "ds-plans-db", "ds-grocery-db"


def make_plan(week: date = WEEK, rationale: str = "") -> MealPlan:
    plan = MealPlan(
        week_start=week,
        rationale=rationale,
        cook_sessions=[
            CookSession(day=week, recipe_id="r1", covers=[week, week + timedelta(days=1)])
        ],
    )
    plan.rebuild_meals()
    return plan


def make_grocery(week: date = WEEK, n: int = 3) -> GroceryList:
    lines = [
        GroceryLine(
            name=f"item {i}",
            quantity=Quantity.of(i + 1, Unit.COUNT),
            category=GroceryCategory.PRODUCE,
            needed_for=["r1"],
        )
        for i in range(n)
    ]
    return GroceryList(
        week_start=week,
        orders=[
            OrderWindow(
                index=0,
                place_on=week,
                covers_start=week,
                covers_end=week + timedelta(days=3),
                lines=lines,
            )
        ],
    )


def test_replanning_a_week_reuses_one_plan_page(wired):
    repo, client, plans_ds, _ = wired
    for _ in range(3):
        repo.save_plan(make_plan())  # a fresh plan each time, as the graph builds it
    assert len(client.live(plans_ds)) == 1


def test_replanning_updates_the_existing_page(wired):
    repo, client, plans_ds, _ = wired
    repo.save_plan(make_plan(rationale="first"))
    repo.save_plan(make_plan(rationale="second"))
    page = client.live(plans_ds)[0]
    text = "".join(t["text"]["content"] for t in page["properties"]["Rationale"]["rich_text"])
    assert text == "second"


def test_grocery_rows_are_replaced_not_appended(wired):
    repo, client, _, grocery_ds = wired
    repo.save_grocery_list(make_grocery(n=3))
    repo.save_grocery_list(make_grocery(n=3))
    repo.save_grocery_list(make_grocery(n=5))
    assert len(client.live(grocery_ds)) == 5


def test_every_grocery_row_is_tagged_with_its_week(wired):
    """Without the week tag there is no way to find last run's rows to replace."""
    repo, client, _, grocery_ds = wired
    repo.save_grocery_list(make_grocery())
    for row in client.live(grocery_ds):
        assert row["properties"]["Week Start"]["date"]["start"] == WEEK.isoformat()


def test_a_different_week_does_not_disturb_the_first(wired):
    repo, client, plans_ds, grocery_ds = wired
    other = WEEK + timedelta(days=7)
    repo.save_plan(make_plan())
    repo.save_grocery_list(make_grocery(n=3))
    repo.save_plan(make_plan(other))
    repo.save_grocery_list(make_grocery(other, n=2))
    assert len(client.live(plans_ds)) == 2
    assert len(client.live(grocery_ds)) == 5


def test_pre_existing_duplicates_are_collapsed(wired):
    """A week that already has two pages ends up with one, not three."""
    repo, client, plans_ds, _ = wired
    props = {"Week Start": {"date": {"start": WEEK.isoformat()}}}
    for _ in range(2):
        client.pages.create(parent={"data_source_id": plans_ds}, properties=dict(props))
    assert len(client.live(plans_ds)) == 2

    repo.save_plan(make_plan())
    assert len(client.live(plans_ds)) == 1
