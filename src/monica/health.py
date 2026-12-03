"""Pre-flight: is every outside dependency usable *right now*?

A background run fails in the worst way when a credential has quietly expired:
halfway through, with nobody watching, or - worse - not at all, because an
unconfigured adapter degrades to a stub and the week is planned against the
seed YAML and an empty calendar. So every scheduled run starts here, and a
failure is a message to the human naming the fix, not a stack trace in a log.

Each check is a real round trip, not a look at whether a setting is filled in:
an expired token is still a non-empty string.

    FAIL  planning cannot run, or would run on stand-in data
    WARN  planning runs; something around it (NYT sync) will not
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

log = logging.getLogger(__name__)


class Status(str, Enum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass
class Check:
    name: str
    status: Status
    detail: str
    fix: str = ""


@dataclass
class HealthReport:
    checks: list[Check] = field(default_factory=list)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.status is Status.FAIL]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.status is Status.WARN]

    @property
    def ok(self) -> bool:
        return not self.failures

    def render(self) -> str:
        mark = {Status.OK: "ok  ", Status.WARN: "WARN", Status.FAIL: "FAIL"}
        lines = []
        for c in self.checks:
            lines.append(f"{mark[c.status]}  {c.name}: {c.detail}")
            if c.fix and c.status is not Status.OK:
                lines.append(f"      fix: {c.fix}")
        return "\n".join(lines)

    def alert(self) -> str:
        """The message for the human: only what is wrong, and what to do."""
        problems = [*self.failures, *self.warnings]
        head = (
            "Monica can't plan until this is fixed:"
            if self.failures
            else "Monica will plan, but something needs attention:"
        )
        body = [f"- {c.name}: {c.detail}" + (f"\n  Fix: {c.fix}" if c.fix else "") for c in problems]
        return "\n".join([head, *body])


# -- individual checks ---------------------------------------------------------


def check_google(credentials: Path, token: Path, calendar_names: list[str]) -> Check:
    from .integrations.calendar.google import REAUTH_FIX, CalendarAuthError, GoogleCalendar

    if not credentials.exists():
        return Check(
            "google calendar",
            Status.FAIL,
            f"no {credentials}",
            "create a Desktop OAuth client and save its JSON there (scripts/README.md)",
        )
    try:
        calendar = GoogleCalendar.from_credentials(
            credentials, token, calendar_names=calendar_names or None, interactive=False
        )
        resolved = calendar.resolve()
    except CalendarAuthError as exc:
        return Check("google calendar", Status.FAIL, str(exc), REAUTH_FIX)
    except LookupError as exc:
        return Check(
            "google calendar",
            Status.FAIL,
            str(exc),
            "fix store.calendars in seed/household.yaml; check_calendar.py --list shows the names",
        )
    except Exception as exc:  # noqa: BLE001 - network, quota, an outage: all reportable
        return Check("google calendar", Status.FAIL, f"{type(exc).__name__}: {exc}")
    return Check("google calendar", Status.OK, f"reading {', '.join(resolved)}")


def check_notion(client, databases: dict[str, str]) -> list[Check]:
    """Token, each database, and each database's schema against `SCHEMAS`."""
    from .integrations.notion.repository import resolve_data_source
    from .integrations.notion.schema import ENV_KEY, SCHEMAS

    try:
        client.users.me()
    except Exception as exc:  # noqa: BLE001 - any failure here is the report
        return [
            Check(
                "notion",
                Status.FAIL,
                f"token rejected ({exc})",
                "check MONICA_NOTION_TOKEN against notion.so/my-integrations",
            )
        ]

    checks = []
    for name, wanted in SCHEMAS.items():
        db = databases.get(name)
        if not db:
            checks.append(
                Check(f"notion {name}", Status.FAIL, "not configured", f"set {ENV_KEY[name]} in .env")
            )
            continue
        try:
            ds = resolve_data_source(client, db)
            have = client.data_sources.retrieve(data_source_id=ds).get("properties") or {}
        except Exception as exc:  # noqa: BLE001 - any failure here is the report
            checks.append(
                Check(
                    f"notion {name}",
                    Status.FAIL,
                    f"cannot read the database ({exc})",
                    "share it with the integration: ... -> Connections",
                )
            )
            continue
        missing = sorted(set(wanted) - set(have))
        if missing:
            checks.append(
                Check(
                    f"notion {name}",
                    Status.FAIL,
                    f"missing properties {missing}",
                    "run scripts/bootstrap_notion.py <parent page id>; it only adds what is missing",
                )
            )
        else:
            checks.append(Check(f"notion {name}", Status.OK, f"{len(have)} properties"))
    return checks


def check_telegram(token: str, chat_ids: list[int], *, http=None) -> Check:
    from .integrations.telegram.notify import TelegramNotifier

    if not token or not chat_ids:
        return Check(
            "telegram",
            Status.FAIL,
            "not configured - approvals and alerts have nowhere to go",
            "set MONICA_TELEGRAM_BOT_TOKEN and MONICA_TELEGRAM_ALLOWED_CHAT_IDS (scripts/README.md)",
        )
    try:
        name = TelegramNotifier(token, chat_ids, client=http).check()
    except Exception as exc:  # noqa: BLE001 - any failure here is the report
        return Check("telegram", Status.FAIL, f"bot token rejected ({exc})", "re-copy it from @BotFather")
    return Check("telegram", Status.OK, f"@{name} -> {len(chat_ids)} chat(s)")


def check_nyt(cookie: str, probe_recipe_id: str | None, *, http=None) -> Check:
    """WARN, never FAIL: NYT feeds the notes sync, not planning."""
    from .ingestion.nyt import NotAuthenticated, NytCookingClient

    if not cookie:
        return Check("nyt cooking", Status.WARN, "no cookie; notes will not sync", "set MONICA_NYT_COOKIE")
    if not probe_recipe_id:
        return Check("nyt cooking", Status.OK, "cookie set (no NYT recipe to probe with)")
    try:
        with NytCookingClient(cookie, client=http) as nyt:
            result = nyt.private_notes(probe_recipe_id)
    except NotAuthenticated as exc:
        return Check(
            "nyt cooking",
            Status.WARN,
            str(exc),
            "copy a fresh NYT-S cookie from a signed-in browser into MONICA_NYT_COOKIE",
        )
    if result.error:
        return Check("nyt cooking", Status.WARN, result.error)
    return Check("nyt cooking", Status.OK, "cookie accepted")


def check_anthropic(api_key: str, model: str, *, client=None) -> Check:
    """WARN, never FAIL: the LLM reads photos, PDFs and pages without recipe
    markup in the bot, but planning does not need it.

    Looks up the parsing model, which costs nothing and proves both the key
    and the model id - a retired model id fails every parse the same way a
    bad key does.
    """
    fix = "set MONICA_ANTHROPIC_API_KEY in .env (console.anthropic.com -> API keys)"
    if not api_key:
        return Check("anthropic", Status.WARN, "no key; the bot cannot read photos or PDFs", fix)
    try:
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key)
        client.models.retrieve(model)
    except Exception as exc:  # noqa: BLE001 - any failure is a warning with the fix
        return Check("anthropic", Status.WARN, f"{type(exc).__name__}: {exc}", fix)
    return Check("anthropic", Status.OK, f"key accepted; parsing with {model}")


def check_checkpoints(path: Path) -> Check:
    """The approval wait can last hours; the checkpoint store must be writable."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab"):
            pass
    except OSError as exc:
        return Check("checkpoints", Status.FAIL, f"cannot write {path} ({exc})")
    return Check("checkpoints", Status.OK, str(path))


# -- everything ------------------------------------------------------------


def run_checks(settings=None) -> HealthReport:
    from .config import settings as default_settings
    from .ingestion.nyt import recipe_id_from_url
    from .seed import loader

    s = settings or default_settings
    profile = loader.load_household()
    report = HealthReport()

    report.checks.append(
        check_google(
            Path(s.google_credentials_path), Path(s.google_token_path), profile.store.calendars
        )
    )

    if s.notion_token:
        from notion_client import Client

        report.checks += check_notion(
            Client(auth=s.notion_token),
            {
                "Recipes": s.notion_recipes_db,
                "Pantry": s.notion_pantry_db,
                "Meal Plans": s.notion_plans_db,
                "Grocery List": s.notion_grocery_db,
            },
        )
    else:
        report.checks.append(
            Check(
                "notion",
                Status.FAIL,
                "no token - would plan from the seed YAML",
                "set MONICA_NOTION_TOKEN in .env",
            )
        )

    report.checks.append(check_telegram(s.telegram_bot_token, s.telegram_allowed_chat_ids))

    probe = next(
        (rid for r in loader.load_recipes() if (rid := recipe_id_from_url(r.source_url))), None
    )
    report.checks.append(check_nyt(s.nyt_cookie, probe))
    report.checks.append(check_anthropic(s.anthropic_api_key, s.parsing_model))
    report.checks.append(check_checkpoints(Path(s.checkpoint_db)))
    return report
