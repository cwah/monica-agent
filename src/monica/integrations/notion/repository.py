"""Notion-backed repositories.

Notion is both the database and the UI here, which drives two rules:

1. **Never overwrite page content wholesale.** Properties are safe to replace;
   blocks hold human writing. The Household Modifications callout is replaced
   only as a whole block, and only when we are the ones changing it.
2. **Validate on read.** Anything a human can edit in a Notion UI will
   eventually be edited into a shape the code did not expect. Rows that fail
   validation are skipped and reported rather than crashing a planning run.

A wrinkle from the 2025-09 Notion API: a *database* is now a container for one
or more *data sources*, and it is the data source that holds the schema and
answers queries. Pages are created with a `data_source_id` parent, not a
`database_id`. Config still stores database ids because that is what a URL gives
you, so each repository resolves its data source once on first use.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from datetime import date, timedelta

from ...models import (
    GroceryList,
    MealPlan,
    PantryItem,
    PantrySnapshot,
    Quantity,
    Recipe,
    RecipeSummary,
    StapleRule,
    Unit,
)
from . import mappers

log = logging.getLogger(__name__)


def resolve_data_source(client, database_id: str) -> str:
    """The id of a database's first data source.

    Monica creates single-source databases, so "first" is unambiguous. A
    database a human has since split would need explicit selection.
    """
    sources = client.databases.retrieve(database_id=database_id).get("data_sources") or []
    if not sources:
        raise RuntimeError(f"database {database_id} has no data source")
    return sources[0]["id"]


#: Heading over the photo a recipe was read from (`attach_original`).
ORIGINAL_HEADING = "Original recipe"

#: The Notion properties a re-import may write: `Recipe.SOURCE_FIELDS` as stored.
_SOURCE_PROPERTIES = frozenset({
    "Source URL", "Author", "Servings", "Total Minutes", "Source Stars", "Source Reviews",
})

class _DataSourceBacked:
    """Resolves database id -> data source id once, lazily."""

    def __init__(self, client, database_id: str) -> None:
        self._client = client
        self._db = database_id
        self.__ds: str | None = None

    @property
    def _ds(self) -> str:
        if self.__ds is None:
            self.__ds = resolve_data_source(self._client, self._db)
        return self.__ds

    @property
    def _parent(self) -> dict:
        return {"type": "data_source_id", "data_source_id": self._ds}


#: A page that fails to load is not a page that does not exist. Reading blocks
#: is several requests per recipe, so a transient timeout is ordinary - and
#: dropping the page silently means planning from an incomplete library without
#: anyone noticing.
_READ_ATTEMPTS = 3
_RETRY_PAUSE_SECONDS = 1.5


class SkippedPages(RuntimeError):
    """Raised when too much of the library could not be read."""


class NotionRecipeRepository(_DataSourceBacked):

    # -- read ------------------------------------------------------------

    def list_recipes(self, *, only_active: bool = True) -> list[Recipe]:
        """Every recipe. Raises if a meaningful share could not be read.

        Returning a short list quietly is the dangerous failure: the planner
        would choose from whatever happened to load, and the only symptom is a
        slightly worse plan.
        """
        recipes: list[Recipe] = []
        skipped: list[str] = []
        cursor = None
        while True:
            payload = {"data_source_id": self._ds, "page_size": 100}
            if cursor:
                payload["start_cursor"] = cursor
            response = self._client.data_sources.query(**payload)

            for page in response["results"]:
                try:
                    recipes.append(self._hydrate(page))
                except Exception:
                    log.exception("skipping unreadable recipe page %s", page.get("id"))
                    skipped.append(page.get("id", "?"))

            if not response.get("has_more"):
                break
            cursor = response.get("next_cursor")

        self.last_skipped = skipped
        if skipped and len(skipped) > max(1, len(recipes) // 10):
            raise SkippedPages(
                f"{len(skipped)} of {len(recipes) + len(skipped)} recipe pages could not be "
                f"read; refusing to plan from a partial library"
            )
        if skipped:
            log.error("%d recipe page(s) skipped: %s", len(skipped), skipped)
        return recipes

    def recipe_index(self) -> list[RecipeSummary]:
        summaries: list[RecipeSummary] = []
        cursor = None
        while True:
            payload = {"data_source_id": self._ds, "page_size": 100}
            if cursor:
                payload["start_cursor"] = cursor
            response = self._client.data_sources.query(**payload)
            for page in response["results"]:
                props = page.get("properties", {})
                summaries.append(RecipeSummary(
                    id=mappers.read_rich_text(props.get("Slug")) or page["id"],
                    title=mappers.read_rich_text(props.get("Name")) or "Untitled",
                    source_url=mappers.read_url(props.get("Source URL")),
                    has_cover=bool(page.get("cover")),
                ))
            if not response.get("has_more"):
                return summaries
            cursor = response.get("next_cursor")

    def get_recipe(self, recipe_id: str) -> Recipe | None:
        response = self._client.data_sources.query(
            data_source_id=self._ds,
            filter={"property": "Slug", "rich_text": {"equals": recipe_id}},
            page_size=1,
        )
        results = response.get("results", [])
        return self._hydrate(results[0]) if results else None

    def _hydrate(self, page: dict) -> Recipe:
        blocks = self._blocks_with_children(page["id"])
        return mappers.RecipeMapper.from_page(
            page,
            ingredients=mappers.parse_ingredient_blocks(blocks),
            mods=mappers.parse_modifications_callout(blocks),
        )

    def _children(self, block_id: str) -> dict:
        """One children request, retried - timeouts here are common and transient."""
        import time

        last: Exception | None = None
        for attempt in range(_READ_ATTEMPTS):
            try:
                return self._client.blocks.children.list(block_id=block_id, page_size=100)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt + 1 < _READ_ATTEMPTS:
                    time.sleep(_RETRY_PAUSE_SECONDS * (attempt + 1))
        raise last  # type: ignore[misc]

    def _blocks_with_children(self, block_id: str, depth: int = 0) -> list[dict]:
        """Fetch children, one level deep - enough for the callout's paragraphs."""
        if depth > 1:
            return []
        response = self._children(block_id)
        blocks = response.get("results", [])
        for block in blocks:
            if block.get("has_children"):
                block["children"] = self._blocks_with_children(block["id"], depth + 1)
        return blocks

    # -- write -----------------------------------------------------------

    def upsert_recipe(self, recipe: Recipe) -> Recipe:
        existing = self.get_recipe(recipe.id)
        properties = mappers.RecipeMapper.to_properties(recipe)

        if existing and existing.notion_page_id:
            # Re-ingesting from source: update properties and the base ingredient
            # blocks, and MERGE modifications rather than picking a winner.
            #
            # Replacing would lose notes written in Notion; keeping Notion's
            # would lose notes written in the NYT Cooking app, which is where
            # this household writes notes for NYT recipes. Both are real, so
            # both survive. Deduplication is on the note text.
            self._client.pages.update(page_id=existing.notion_page_id, properties=properties)
            recipe = recipe.model_copy(
                update={
                    "notion_page_id": existing.notion_page_id,
                    "modifications": _merge_modifications(
                        existing.modifications, recipe.modifications
                    ),
                }
            )
            self._replace_modifications_callout(existing.notion_page_id, recipe)
            return recipe

        children = mappers.ingredients_to_blocks(recipe)
        children.append(mappers.modifications_callout(recipe.modifications))
        page = self._client.pages.create(
            parent=self._parent,
            properties=properties,
            children=children,
            **(
                {"cover": {"type": "external", "external": {"url": str(recipe.cover_image_url)}}}
                if recipe.cover_image_url
                else {}
            ),
        )
        return recipe.model_copy(update={"notion_page_id": page["id"]})

    def refresh_from_source(self, recipe: Recipe) -> Recipe | None:
        """Write only what the source owns, and swap the ingredient bullets.

        `upsert_recipe` on an existing page updates properties and notes but
        never the ingredient blocks, so a re-import through it would keep the
        very lines it was meant to fix - and would overwrite every property
        the household edited.

        New bullets are appended before the old ones are deleted, so a failure
        part-way leaves the list twice rather than not at all; the notes
        callout is then re-added so it sits below the ingredients again.
        """
        existing = self.get_recipe(recipe.id)
        if existing is None or not existing.notion_page_id:
            return None
        merged = existing.refreshed_from(recipe)
        page_id = existing.notion_page_id
        properties = mappers.RecipeMapper.to_properties(merged)
        self._client.pages.update(
            page_id=page_id,
            properties={k: v for k, v in properties.items() if k in _SOURCE_PROPERTIES},
        )

        old = [b["id"] for b in self._top_level_blocks(page_id) if b.get("type") == "bulleted_list_item"]
        bullets = mappers.ingredients_to_blocks(merged)
        for start in range(0, len(bullets), 100):  # Notion appends at most 100 at a time
            self._client.blocks.children.append(block_id=page_id, children=bullets[start:start + 100])
        for block_id in old:
            self._client.blocks.delete(block_id=block_id)
        self._replace_modifications_callout(page_id, merged)
        return merged

    def _top_level_blocks(self, page_id: str) -> list[dict]:
        blocks, cursor = [], None
        while True:
            kwargs = {"block_id": page_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            response = self._client.blocks.children.list(**kwargs)
            blocks.extend(response.get("results", []))
            if not response.get("has_more"):
                return blocks
            cursor = response.get("next_cursor")

    def set_cover_from_bytes(self, page_id: str, data: bytes, filename: str, media_type: str) -> bool:
        """Upload an image and make it the page cover.

        A gallery view shows page covers, so this is what turns a list of titles
        into something you can actually scan. Notion wants a three-step upload -
        create, send, then reference the upload id.
        """
        try:
            upload_id = self._upload(data, filename, media_type)
            self._client.pages.update(
                page_id=page_id,
                cover={"type": "file_upload", "file_upload": {"id": upload_id}},
            )
            return True
        except Exception:
            log.exception("could not set cover on %s", page_id)
            return False

    def attach_original(self, page_id: str, data: bytes, filename: str, media_type: str) -> bool:
        """Keep the photo a recipe was read from, in the page body.

        Notion holds a recipe's ingredients but not its method, and a photo of
        a cookbook page has no link to go back to - without this, the steps
        are gone the moment the recipe is saved. Added under its own heading,
        after everything else; never the cover, since a picture of a printed
        page makes a poor gallery tile.
        """
        try:
            old = self._original_blocks(page_id)
            upload_id = self._upload(data, filename, media_type)
            self._client.blocks.children.append(block_id=page_id, children=[
                {"object": "block", "type": "heading_2",
                 "heading_2": {"rich_text": mappers.rich_text(ORIGINAL_HEADING)}},
                {"object": "block", "type": "image",
                 "image": {"type": "file_upload", "file_upload": {"id": upload_id}}},
            ])
        except Exception:
            log.exception("could not attach the original photo to %s", page_id)
            return False
        # A Replace from a new photo swaps the old one out - after the new one
        # is in, so a failure leaves two photos rather than none.
        for block_id in old:
            try:
                self._client.blocks.delete(block_id=block_id)
            except Exception:
                log.exception("could not remove the old original photo %s", block_id)
        return True

    def _original_blocks(self, page_id: str) -> list[str]:
        """The ids of each Original recipe heading and the image under it."""
        found, previous_was_heading = [], False
        for block in self._top_level_blocks(page_id):
            kind = block.get("type")
            if kind == "heading_2":
                text = "".join(t.get("plain_text", "") for t in block["heading_2"].get("rich_text", []))
                previous_was_heading = text.strip() == ORIGINAL_HEADING
                if previous_was_heading:
                    found.append(block["id"])
                continue
            if previous_was_heading and kind == "image":
                found.append(block["id"])
            previous_was_heading = False
        return found

    def set_dish_photo(self, recipe_id: str, data: bytes, filename: str, media_type: str) -> bool | None:
        """Make the household's photo of the cooked dish the gallery cover.

        Returns None if the recipe is not in the library. One query for the
        page, no block reads.
        """
        response = self._client.data_sources.query(
            data_source_id=self._ds,
            filter={"property": "Slug", "rich_text": {"equals": recipe_id}},
            page_size=1,
        )
        results = response.get("results", [])
        if not results:
            return None
        return self.set_cover_from_bytes(results[0]["id"], data, filename, media_type)

    def _upload(self, data: bytes, filename: str, media_type: str) -> str:
        """Notion's three-step upload, first two steps: create, send. Returns the id."""
        upload = self._client.file_uploads.create(
            filename=filename, content_type=media_type, mode="single_part"
        )
        self._client.file_uploads.send(file_upload_id=upload["id"], file=(filename, data, media_type))
        return upload["id"]

    def set_cover_from_url(self, page_id: str, url: str) -> bool:
        """Point the cover at an image hosted elsewhere. No upload, no copy."""
        try:
            self._client.pages.update(
                page_id=page_id, cover={"type": "external", "external": {"url": url}}
            )
            return True
        except Exception:
            log.exception("could not set external cover on %s", page_id)
            return False

    def has_cover(self, page_id: str) -> bool:
        try:
            return bool(self._client.pages.retrieve(page_id=page_id).get("cover"))
        except Exception:  # noqa: BLE001
            return False

    def record_cook(self, recipe_id: str, *, rating: int | None = None) -> Recipe | None:
        recipe = self.get_recipe(recipe_id)
        if recipe is None or not recipe.notion_page_id:
            return None
        props: dict = {"Times Cooked": {"number": recipe.times_cooked + 1}}
        if rating is not None:
            props["User Rating"] = {"number": rating}
        self._client.pages.update(page_id=recipe.notion_page_id, properties=props)
        return recipe.model_copy(
            update={
                "times_cooked": recipe.times_cooked + 1,
                "user_rating": rating if rating is not None else recipe.user_rating,
            }
        )

    def add_note(self, recipe_id: str, note) -> Recipe | None:
        recipe = self.get_recipe(recipe_id)
        if recipe is None or not recipe.notion_page_id:
            return None
        merged = _merge_modifications(recipe.modifications, [note])
        if len(merged) == len(recipe.modifications):
            return recipe  # already there, under some spelling
        recipe = recipe.model_copy(update={"modifications": merged})
        self._replace_modifications_callout(recipe.notion_page_id, recipe)
        return recipe

    def _replace_modifications_callout(self, page_id: str, recipe: Recipe) -> None:
        """Append a fresh callout, then delete the old one. Never edits siblings.

        In that order so a failure in between leaves the notes twice (healed by
        the next merge) rather than not at all.
        """
        old = []
        for block in self._client.blocks.children.list(block_id=page_id).get("results", []):
            if block.get("type") != "callout":
                continue
            heading = "".join(
                t.get("plain_text", "") for t in block["callout"].get("rich_text", [])
            )
            if mappers.MODIFICATIONS_HEADING in heading:
                old.append(block["id"])
        self._client.blocks.children.append(
            block_id=page_id, children=[mappers.modifications_callout(recipe.modifications)]
        )
        for block_id in old:
            self._client.blocks.delete(block_id=block_id)


class NotionPantryRepository(_DataSourceBacked):
    def _rows(self, name: str | None = None) -> list[dict]:
        """Every row, or every row with this name. Pages through.

        A pantry past 100 rows read as its first 100, and the missing stock
        showed up only as things bought that were already in the house.
        """
        rows: list[dict] = []
        cursor = None
        while True:
            payload = {"data_source_id": self._ds, "page_size": 100}
            if name is not None:
                payload["filter"] = {"property": "Name", "title": {"equals": name}}
            if cursor:
                payload["start_cursor"] = cursor
            response = self._client.data_sources.query(**payload)
            rows.extend(response.get("results", []))
            if not response.get("has_more"):
                return rows
            cursor = response.get("next_cursor")

    def snapshot(self, on: date) -> PantrySnapshot:
        items: list[PantryItem] = []
        staples: list[StapleRule] = []

        for page in self._rows():
            props = page.get("properties", {})
            name = mappers.read_rich_text(props.get("Name"))
            if not name:
                continue

            quantity = _read_quantity(props)
            category = mappers.read_select(props.get("Category")) or "pantry"

            if mappers.read_checkbox(props.get("Recurring")):
                staples.append(
                    StapleRule(
                        name=name,
                        product=mappers.read_rich_text(props.get("Product")) or name,
                        category=category,
                        cadence_days=int(mappers.read_number(props.get("Cadence Days")) or 7),
                        quantity_per_purchase=quantity,
                        last_purchased=_read_date(props.get("Last Purchased")),
                    )
                )
            else:
                items.append(
                    PantryItem(
                        name=name,
                        quantity=quantity,
                        category=category,
                        is_staple=mappers.read_checkbox(props.get("Assumed On Hand")),
                        verified_on=_read_date(props.get("Verified On")),
                        used_for_week=_read_date(props.get("Used For Week")),
                        notion_page_id=page["id"],
                    )
                )

        return PantrySnapshot(captured_at=on, items=items, staples=staples)

    def mark_purchased(self, staple_name: str, on: date) -> None:
        for page in self._rows(staple_name):
            props = page.get("properties", {})
            if not mappers.read_checkbox(props.get("Recurring")):
                continue
            last = _read_date(props.get("Last Purchased"))
            if last is not None and last >= on:
                continue
            self._client.pages.update(
                page_id=page["id"],
                properties={"Last Purchased": {"date": {"start": on.isoformat()}}},
            )

    def record_use(self, item_name: str, amount: Quantity, *, week_start: date) -> bool:
        changed = False
        for page in self._rows(item_name):
            props = page.get("properties", {})
            if mappers.read_checkbox(props.get("Recurring")):
                continue
            if _read_date(props.get("Used For Week")) == week_start:
                continue
            on_hand = _read_quantity(props)
            if not on_hand.can_add(amount):
                log.warning("cannot draw %r from %r of %s", amount, on_hand, item_name)
                continue
            left = on_hand - amount
            # "Verified On" is deliberately untouched: arithmetic is not a check.
            self._client.pages.update(
                page_id=page["id"],
                properties={
                    "Quantity": {"number": float(left.amount)},
                    "Used For Week": {"date": {"start": week_start.isoformat()}},
                },
            )
            changed = True
        return changed


class NotionPlanRepository:
    """Plans and grocery lists, keyed by week.

    Both writes are idempotent: a week has exactly one plan page and one set of
    grocery rows, however many times it is planned. Without that, every replan -
    and every run during development - leaves another copy behind, and the
    database stops being a source of truth.
    """

    def __init__(self, client, plans_db: str, grocery_db: str) -> None:
        self._client = client
        self._plans = _DataSourceBacked(client, plans_db)
        self._grocery = _DataSourceBacked(client, grocery_db)

    def _rows_for_week(self, source: _DataSourceBacked, week_start: date) -> list[dict]:
        """Every row tagged with this week. Pages through; there can be many."""
        rows: list[dict] = []
        cursor = None
        while True:
            payload = {
                "data_source_id": source._ds,
                "filter": {"property": "Week Start", "date": {"equals": week_start.isoformat()}},
                "page_size": 100,
            }
            if cursor:
                payload["start_cursor"] = cursor
            response = self._client.data_sources.query(**payload)
            rows.extend(response.get("results", []))
            if not response.get("has_more"):
                return rows
            cursor = response.get("next_cursor")

    def _archive(self, pages: list[dict]) -> int:
        for page in pages:
            try:
                self._client.pages.update(page_id=page["id"], archived=True)
            except Exception:
                log.exception("could not archive %s", page.get("id"))
        return len(pages)

    def save_plan(self, plan: MealPlan) -> MealPlan:
        properties = {
            "Name": {"title": mappers.rich_text(f"Week of {plan.week_start.isoformat()}")},
            "Week Start": {"date": {"start": plan.week_start.isoformat()}},
            "Status": {"select": {"name": plan.status.value}},
            "Revision": {"number": plan.revision},
            "Rationale": {"rich_text": mappers.rich_text(plan.rationale[:2000])},
            # Denormalised so history can be read back without parsing page
            # blocks - the planner needs it on every run. One entry per cook,
            # "main+side" when there is a side: lined up with Cook Days by
            # position, and slugs never contain "+".
            "Recipe Ids": {
                "rich_text": mappers.rich_text(
                    ",".join(
                        s.recipe_id + (f"+{s.side_recipe_id}" if s.side_recipe_id else "")
                        for s in plan.cook_sessions
                    )
                )
            },
            "Cook Days": {
                "rich_text": mappers.rich_text(
                    ",".join(s.day.isoformat() for s in plan.cook_sessions)
                )
            },
        }
        page_id = plan.notion_page_id
        if page_id is None:
            # Re-planning a week must land on the same page rather than adding
            # another. The in-memory plan has no page id, so match on the week.
            existing = self._rows_for_week(self._plans, plan.week_start)
            if existing:
                page_id = existing[0]["id"]
                self._archive(existing[1:])  # tidy any earlier duplicates

        if page_id:
            self._client.pages.update(page_id=page_id, properties=properties)
            self._replace_plan_blocks(page_id, plan)
            return plan.model_copy(update={"notion_page_id": page_id})

        page = self._client.pages.create(
            parent=self._plans._parent,
            properties=properties,
            children=self._plan_blocks(plan),
        )
        return plan.model_copy(update={"notion_page_id": page["id"]})

    def _replace_plan_blocks(self, page_id: str, plan: MealPlan) -> None:
        """Swap the day list. Properties update in place; blocks do not."""
        for block in self._client.blocks.children.list(block_id=page_id).get("results", []):
            if block.get("type") == "bulleted_list_item":
                try:
                    self._client.blocks.delete(block_id=block["id"])
                except Exception:
                    log.exception("could not delete block %s", block.get("id"))
        self._client.blocks.children.append(block_id=page_id, children=self._plan_blocks(plan))

    def _plan_blocks(self, plan: MealPlan) -> list[dict]:
        rows = []
        for meal in plan.meals:
            label = meal.recipe_id or meal.note or "-"
            rows.append(
                {
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {
                        "rich_text": mappers.rich_text(
                            f"{meal.day:%a %b %-d} - {meal.kind.value}: {label}"
                        )
                    },
                }
            )
        return rows

    def confirm_cook(self, week_start: date, recipe_id: str) -> None:
        rows = self._rows_for_week(self._plans, week_start)
        if not rows:
            raise LookupError(f"no plan found for the week of {week_start}")
        page = rows[0]
        current = [
            i for i in mappers.read_rich_text(page["properties"].get("Cooked Ids")).split(",") if i
        ]
        if recipe_id not in current:
            current.append(recipe_id)
        self._client.pages.update(
            page_id=page["id"],
            properties={"Cooked Ids": {"rich_text": mappers.rich_text(",".join(current))}},
        )

    def cooked_this_week(self, week_start: date) -> list[str]:
        rows = self._rows_for_week(self._plans, week_start)
        if not rows:
            return []
        raw = mappers.read_rich_text(rows[0]["properties"].get("Cooked Ids"))
        return [i for i in raw.split(",") if i]

    def recent_cooks(self, before: date, days: int) -> list[tuple[date, str]]:
        earliest = before - timedelta(days=days)
        response = self._client.data_sources.query(
            data_source_id=self._plans._ds,
            filter={
                "and": [
                    {"property": "Week Start", "date": {"on_or_after": earliest.isoformat()}},
                    {"property": "Week Start", "date": {"before": before.isoformat()}},
                ]
            },
            page_size=100,
        )
        out: list[tuple[date, str]] = []
        for page in response.get("results", []):
            props = page.get("properties", {})
            ids = [i for i in mappers.read_rich_text(props.get("Recipe Ids")).split(",") if i]
            days_raw = [d for d in mappers.read_rich_text(props.get("Cook Days")).split(",") if d]
            for i, entry in enumerate(ids):
                try:
                    when = date.fromisoformat(days_raw[i]) if i < len(days_raw) else None
                except ValueError:
                    when = None
                if when and earliest <= when < before:
                    # "main+side": the side was cooked that day too, and its
                    # recency matters as much as the main's.
                    out += [(when, recipe_id) for recipe_id in entry.split("+") if recipe_id]
        return out

    def save_grocery_list(self, grocery: GroceryList) -> GroceryList:
        """Replace this week's rows wholesale.

        A grocery list is regenerated as a unit, so reconciling row by row would
        be more code and more ways to be wrong than archiving and rewriting.
        """
        stale = self._rows_for_week(self._grocery, grocery.week_start)
        if stale:
            log.info("replacing %d grocery rows for %s", len(stale), grocery.week_start)
            self._archive(stale)

        for order in grocery.orders:
            for line in order.lines:
                self._client.pages.create(
                    parent=self._grocery._parent,
                    properties={
                        "Week Start": {"date": {"start": grocery.week_start.isoformat()}},
                        "Name": {"title": mappers.rich_text(line.name)},
                        "Quantity": {"rich_text": mappers.rich_text(line.quantity.humanized())},
                        "Category": {"select": {"name": line.category.value}},
                        "Order": {"number": order.index},
                        "Place On": {"date": {"start": order.place_on.isoformat()}},
                        "Needed For": {
                            "rich_text": mappers.rich_text(", ".join(line.needed_for))
                        },
                        "Needs Review": {"checkbox": line.needs_review},
                        # Why it needs review. A checkbox alone says "look at
                        # this" without saying what to look for.
                        "Note": {"rich_text": mappers.rich_text(line.note)},
                    },
                )
        return grocery


def _normalise(text: str) -> str:
    """Comparison key for deduplicating notes across sources.

    The same note arrives shaped differently depending on where it came from:
    NYT's API uses <br> line breaks, while the Notion callout round-trips as a
    single run-on line. Whitespace is therefore not meaningful here, and
    ignoring it entirely is what stops a sync re-adding notes it already has.
    """
    folded = unicodedata.normalize("NFKC", text)
    for glyph, plain in _FRACTIONS.items():
        folded = folded.replace(glyph, plain)
    # Punctuation also varies - straight vs curly quotes, "1/2" vs "1 / 2" -
    # and none of it distinguishes two genuinely different notes.
    return re.sub(r"[^0-9a-z]", "", folded.lower())


#: NFKC leaves vulgar fractions as "1<U+2044>2"; recipes write them both ways.
_FRACTIONS = {
    "\u00bd": "1/2", "\u2153": "1/3", "\u2154": "2/3", "\u00bc": "1/4",
    "\u00be": "3/4", "\u215b": "1/8", "\u2044": "/",
}


def _merge_modifications(existing, incoming):
    """Union of both sides, deduplicated on note text, existing order first.

    Notes carrying structure (added or removed ingredients) win over a plain
    text copy of the same note, since the structured version is what actually
    changes the shopping list.
    """
    # Deduplicate the existing side too, not just incoming against it. Earlier
    # merges ran before notes round-tripped cleanly, so some pages accumulated
    # copies of the same note; healing them on write beats a one-off repair.
    merged: list = []
    by_text: dict[str, int] = {}
    for mod in existing:
        key = _normalise(mod.note)
        if key in by_text:
            if mod.is_structural and not merged[by_text[key]].is_structural:
                merged[by_text[key]] = mod
            continue
        by_text[key] = len(merged)
        merged.append(mod)

    for mod in incoming:
        key = _normalise(mod.note)
        if key in by_text:
            seen = merged[by_text[key]]
            if mod.is_structural and not seen.is_structural:
                merged[by_text[key]] = mod
            continue
        merged.append(mod)
    return merged


def _read_quantity(props: dict) -> Quantity:
    amount = mappers.read_number(props.get("Quantity"))
    unit = mappers.read_select(props.get("Unit")) or "count"
    return Quantity.of(amount, Unit(unit)) if amount is not None else Quantity.unspecified()


def _read_date(prop: dict | None) -> date | None:
    if not prop or not prop.get("date"):
        return None
    raw = prop["date"].get("start")
    return date.fromisoformat(raw[:10]) if raw else None
