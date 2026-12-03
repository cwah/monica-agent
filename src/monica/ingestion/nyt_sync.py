"""NYT Cooking against the recipe library: notes in, missing recipes out.

Two jobs, sharing one (slow) read of the library:

- **Notes**: private notes on recipes already in Monica are merged in. A recipe
  that fails to fetch is reported and left alone, never treated as "no notes",
  and nothing is deleted.
- **Missing recipes**: the Recipe Box folder that feeds Monica ("On Rotation")
  is compared with the library, and every recipe not yet imported is listed,
  each with an Import button (`nyt_import.py`). Nothing is imported unasked.

Shared by `scripts/sync_nyt.py` and the bot's /nyt command, so they cannot drift.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..integrations.notion.repository import _merge_modifications
from ..models.recipe import HouseholdModification, Recipe
from .nyt import (
    CollectionResult,
    NotAuthenticated,
    NytCookingClient,
    SavedRecipe,
    recipe_id_from_url,
)

#: Import buttons per message. Telegram's own cap is about 100; this keeps a
#: message to one screen or so.
BUTTONS_PER_MESSAGE = 30


@dataclass
class ChatMessage:
    text: str
    #: Recipes to offer an Import button for, in this message.
    importable: list[SavedRecipe] = field(default_factory=list)


@dataclass
class RecipeOutcome:
    title: str
    #: "added", "unchanged" or "failed".
    status: str
    total_notes: int = 0
    new_notes: list[HouseholdModification] = field(default_factory=list)
    error: str | None = None


@dataclass
class NotesSyncReport:
    library_size: int = 0
    outcomes: list[RecipeOutcome] = field(default_factory=list)
    #: Set when NYT rejected the cookie part-way. Outcomes before it still stand.
    auth_error: str | None = None
    dry_run: bool = False
    #: The Recipe Box folder, when one is configured and was reached.
    collection: CollectionResult | None = None
    #: Folder recipes not in the library. Meaningful only if the folder fetched.
    missing: list[SavedRecipe] = field(default_factory=list)

    def count(self, status: str) -> int:
        return sum(1 for o in self.outcomes if o.status == status)

    @property
    def notes_added(self) -> int:
        return sum(len(o.new_notes) for o in self.outcomes)


def sync_notes(
    recipes,
    nyt: NytCookingClient,
    *,
    dry_run: bool = False,
    collection_id: int | None = None,
) -> NotesSyncReport:
    """Merge private notes into every NYT recipe in `recipes`; then, if a folder
    is configured, list the folder's recipes the library does not have."""
    library: list[Recipe] = recipes.list_recipes(only_active=False)
    report = NotesSyncReport(library_size=len(library), dry_run=dry_run)
    _sync_notes(recipes, library, nyt, report)
    if collection_id is not None and not report.auth_error:
        _find_missing(library, nyt, collection_id, report)
    return report


def _find_missing(library: list[Recipe], nyt, collection_id: int, report: NotesSyncReport) -> None:
    try:
        report.collection = nyt.collection(collection_id)
    except NotAuthenticated as exc:
        report.auth_error = str(exc)
        return
    if not report.collection.fetched:
        return
    have = {recipe_id_from_url(r.source_url) for r in library} - {None}
    report.missing = sorted(
        (s for s in report.collection.recipes if s.id not in have), key=lambda s: s.title.lower()
    )


def _sync_notes(recipes, library: list[Recipe], nyt, report: NotesSyncReport) -> None:
    for recipe in library:
        nyt_id = recipe_id_from_url(recipe.source_url)
        if not nyt_id:
            continue
        try:
            result = nyt.private_notes(nyt_id)
        except NotAuthenticated as exc:
            report.auth_error = str(exc)
            return

        if not result.fetched:
            report.outcomes.append(RecipeOutcome(recipe.title, "failed", error=result.error))
            continue

        merged = _merge_modifications(recipe.modifications, result.notes)
        # What the merge took from NYT: genuinely new notes, plus structured
        # versions replacing a plain-text copy. Both are real changes.
        new = [m for m in merged if any(m is n for n in result.notes)]
        if not new:
            report.outcomes.append(RecipeOutcome(recipe.title, "unchanged", len(result.notes)))
            continue

        report.outcomes.append(RecipeOutcome(recipe.title, "added", len(result.notes), new))
        if not report.dry_run:
            recipes.upsert_recipe(recipe.model_copy(update={"modifications": merged}))


def messages(report: NotesSyncReport) -> list[ChatMessage]:
    """Everything /nyt has to say: the notes summary, then the missing recipes
    as Import buttons, split so no message carries too many."""
    out = [ChatMessage(summarise(report))]
    folder = report.collection
    if folder is None:
        return out
    name = folder.name or "the Recipe Box folder"
    if not folder.fetched:
        out.append(ChatMessage(f"Could not read {name}: {folder.error}. Not knowing is not the "
                               "same as nothing missing - try /nyt again."))
        return out
    if not report.missing:
        out.append(ChatMessage(f"{name}: all {len(folder.recipes)} recipes are in Monica."))
        return out

    chunks = [report.missing[i:i + BUTTONS_PER_MESSAGE]
              for i in range(0, len(report.missing), BUTTONS_PER_MESSAGE)]
    for n, chunk in enumerate(chunks):
        if n == 0:
            text = (f"{name}: {len(report.missing)} of {len(folder.recipes)} recipes are not in "
                    "Monica yet. Tap one to import it - you will see it before it is saved.")
        else:
            text = f"{name}, continued ({n + 1} of {len(chunks)}):"
        out.append(ChatMessage(text, chunk))
    return out


def summarise(report: NotesSyncReport, *, limit: int = 3500) -> str:
    """Plain-text summary for a chat message: changes and failures, not the
    unchanged majority. Kept under Telegram's 4096-character limit."""
    lines: list[str] = []
    if report.auth_error:
        lines += [
            f"NYT rejected the cookie: {report.auth_error}",
            "Paste a fresh NYT-S cookie into MONICA_NYT_COOKIE on the server.",
            "",
        ]
    checked = len(report.outcomes)
    lines.append(
        f"Notes: {report.notes_added} added, {report.count('unchanged')} recipes unchanged, "
        f"{report.count('failed')} failed ({checked} NYT recipes checked)."
    )
    for o in report.outcomes:
        if o.status == "added":
            lines.append(f"+ {o.title}: {len(o.new_notes)} new")
            lines += [f"    {m.note[:120]}" for m in o.new_notes]
        elif o.status == "failed":
            lines.append(f"! {o.title}: {o.error} (left untouched)")
    if report.dry_run:
        lines.append("Dry run - nothing written.")

    text = "\n".join(lines)
    return text if len(text) <= limit else text[: limit - 20].rstrip() + "\n... (truncated)"
