"""Merge NYT Cooking private notes into the recipe library.

Shared by `scripts/sync_nyt.py` and the bot's /nyt command, so the two cannot
drift. The guarantees are the client's: a recipe that fails to fetch is
reported and left alone, never treated as "no notes", and nothing is deleted.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..integrations.notion.repository import _merge_modifications
from ..models.recipe import HouseholdModification, Recipe
from .nyt import NotAuthenticated, NytCookingClient, recipe_id_from_url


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

    def count(self, status: str) -> int:
        return sum(1 for o in self.outcomes if o.status == status)

    @property
    def notes_added(self) -> int:
        return sum(len(o.new_notes) for o in self.outcomes)


def sync_notes(recipes, nyt: NytCookingClient, *, dry_run: bool = False) -> NotesSyncReport:
    """Fetch private notes for every NYT recipe in `recipes` and merge them in."""
    library: list[Recipe] = recipes.list_recipes()
    report = NotesSyncReport(library_size=len(library), dry_run=dry_run)

    for recipe in library:
        nyt_id = recipe_id_from_url(recipe.source_url)
        if not nyt_id:
            continue
        try:
            result = nyt.private_notes(nyt_id)
        except NotAuthenticated as exc:
            report.auth_error = str(exc)
            return report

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
        if not dry_run:
            recipes.upsert_recipe(recipe.model_copy(update={"modifications": merged}))

    return report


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
