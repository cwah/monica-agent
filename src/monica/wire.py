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
    #: Everything standing in for a real service. Fine while setting up; in an
    #: unattended run it means planning against the seed and an empty calendar.
    stubbed: list[str] = field(default_factory=list)

    @property
    def all_live(self) -> bool:
        return all(v == "live" for v in self.parts.values())

    def __str__(self) -> str:
        line = " | ".join(f"{k}: {v}" for k, v in self.parts.items())
        return "\n".join([line, *(f"  - {n}" for n in self.notes)])


class NotLive(RuntimeError):
    """An unattended run was about to use a stand-in for a real service."""


def build(
    *,
    durable: bool = True,
    approver=None,
    interactive: bool = True,
    require_live: bool = False,
) -> tuple[Orchestrator, WiringReport]:
    """Wire the live system.

    `require_live` raises `NotLive` rather than degrading to a stub, and
    `interactive=False` never opens a browser to sign in. A background run
    wants both: a stub plans a plausible week from the wrong data, and a
    sign-in prompt waits forever for nobody.
    """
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
            report.stubbed.append("pantry")
        if not (settings.notion_plans_db and settings.notion_grocery_db):
            report.notes.append("plans/grocery not persisted (database ids missing)")
            report.stubbed.append("plans")
    else:
        recipes, pantry, plans = (
            InMemoryRecipeRepository(),
            InMemoryPantryRepository(),
            InMemoryPlanRepository(),
        )
        report.parts["notion"] = "stub"
        report.stubbed.append("notion")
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
            interactive=interactive,
        )
        report.parts["calendar"] = "live"
        if profile.store.calendars:
            report.notes.append(f"calendars: {', '.join(profile.store.calendars)}")
    else:
        calendar = StaticCalendar()
        report.parts["calendar"] = "stub"
        report.stubbed.append("calendar")
        report.notes.append(f"no {creds} - planning without calendar load")

    # -- Approval --------------------------------------------------------
    if approver is not None:
        report.parts["approval"] = "live"
    else:
        approver = RecordingApprover()
        report.parts["approval"] = "stub"
        report.stubbed.append("approval")
        report.notes.append("approval is recorded, not sent - scripts/run_monica.py wires Telegram")

    if require_live and report.stubbed:
        raise NotLive(f"would run with stand-ins for {', '.join(report.stubbed)}\n{report}")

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
