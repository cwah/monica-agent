"""Build a live Orchestrator from configuration.

Every integration degrades to its in-memory stand-in when unconfigured, so the
system runs at any stage of setup and tells you which half is real:

    from monica.wire import build

    orch, report = build()
    print(report)          # notion: live | calendar: stub | approval: stub

That matters while wiring things up - a missing Notion token should give you a
working planner against the YAML seed, not a stack trace.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import settings
from .graph.orchestrator import Orchestrator
from .graph.serde import build_sqlite_checkpointer
from .integrations.memory import (
    InMemoryHouseholdRepository,
    InMemoryPantryRepository,
    InMemoryPlanRepository,
    InMemoryRecipeRepository,
    RecordingApprover,
    StaticCalendar,
)


@dataclass
class WiringReport:
    """Which adapters are live and which are stubs."""

    parts: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def all_live(self) -> bool:
        return all(v == "live" for v in self.parts.values())

    def __str__(self) -> str:
        line = " | ".join(f"{k}: {v}" for k, v in self.parts.items())
        return "\n".join([line, *(f"  - {n}" for n in self.notes)])


def build(*, durable: bool = True) -> tuple[Orchestrator, WiringReport]:
    report = WiringReport()

    # -- Notion ----------------------------------------------------------
    if settings.has_notion:
        from notion_client import Client

        from .integrations.notion.repository import (
            NotionPantryRepository,
            NotionPlanRepository,
            NotionRecipeRepository,
        )

        client = Client(auth=settings.notion_token)
        recipes = NotionRecipeRepository(client, settings.notion_recipes_db)
        pantry = (
            NotionPantryRepository(client, settings.notion_pantry_db)
            if settings.notion_pantry_db
            else InMemoryPantryRepository()
        )
        plans = (
            NotionPlanRepository(client, settings.notion_plans_db, settings.notion_grocery_db)
            if settings.notion_plans_db and settings.notion_grocery_db
            else InMemoryPlanRepository()
        )
        report.parts["notion"] = "live"
        if not settings.notion_pantry_db:
            report.notes.append("pantry falling back to seed YAML (no MONICA_NOTION_PANTRY_DB)")
        if not (settings.notion_plans_db and settings.notion_grocery_db):
            report.notes.append("plans/grocery not persisted (database ids missing)")
    else:
        recipes, pantry, plans = (
            InMemoryRecipeRepository(),
            InMemoryPantryRepository(),
            InMemoryPlanRepository(),
        )
        report.parts["notion"] = "stub"
        report.notes.append("reading recipes and pantry from seed/ - set MONICA_NOTION_TOKEN to go live")

    # Household stays in version control, never in Notion: a dietary rule
    # change should show up in a diff.
    households = InMemoryHouseholdRepository()
    report.parts["household"] = "seed yaml"

    # -- Calendar --------------------------------------------------------
    creds = Path(settings.google_credentials_path)
    profile = households.load_profile()
    if creds.exists():
        from .integrations.calendar.google import GoogleCalendar

        calendar = GoogleCalendar.from_credentials(
            creds,
            Path(settings.google_token_path),
            settings.google_calendar_ids,
            calendar_names=profile.store.calendars or None,
        )
        report.parts["calendar"] = "live"
        if profile.store.calendars:
            report.notes.append(f"calendars: {', '.join(profile.store.calendars)}")
    else:
        calendar = StaticCalendar()
        report.parts["calendar"] = "stub"
        report.notes.append(f"no {creds} - planning without calendar load")

    # -- Approval --------------------------------------------------------
    approver = RecordingApprover()
    report.parts["approval"] = "stub"
    report.notes.append("approval is recorded, not sent - Telegram is wired separately via bot.py")

    checkpointer = build_sqlite_checkpointer(settings.checkpoint_db) if durable else None
    if durable:
        report.parts["checkpoints"] = str(settings.checkpoint_db)

    orch = Orchestrator(
        households=households,
        recipes=recipes,
        pantry=pantry,
        calendar=calendar,
        approver=approver,
        plans=plans,
        checkpointer=checkpointer,
    )
    return orch, report
