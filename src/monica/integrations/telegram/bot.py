"""Telegram bot: the only human interface.

Four responsibilities:

1. **Ingestion** - a pasted URL, a photo or a PDF becomes a staged recipe the
   user confirms before it is written to Notion. Parsing runs off the event
   loop: a page or an LLM call takes seconds, and the bot answers nothing
   else meanwhile.
2. **Planning** - /plan goes through the runner, exactly like the weekly job:
   a week already waiting is shown again, an approved one is left alone, and
   only a week with no plan is planned, after a health check.
3. **Resuming** - a button tap resumes the suspended run with a decision.
4. **After dinner** - on a cook night it asks whether the meal happened, logs
   it, and takes the next message as a note on that recipe. /note does the
   same for any recipe, found by part of its title.
5. **Changing a waiting plan** - "swap tuesday" (or the Swap button) replaces
   one cook and keeps the rest; any other message about the list ("add 2
   lemons", "we have rice") is read into edits and applied after one tap.
   Both go back through the graph and come back for approval.

Authorisation is a hard allowlist on chat id. This bot can eventually place
grocery orders, so an unknown chat gets nothing, not even an error that confirms
the bot exists.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from datetime import date, timedelta
from typing import Any

from telegram import BotCommand, BotCommandScopeChat, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ... import cooked, grocery_edits
from ...graph.state import ApprovalDecision, SwapRequest, recipe_lookup
from ...models import GroceryEdit, GroceryList, MealPlan
from . import keyboards as kb
from . import render

log = logging.getLogger(__name__)

URL_PATTERN = r"https?://\S+"

#: How long after "Made it" the next message still counts as that recipe's
#: note. Past it, a message typed the next day would land on last night's dish.
NOTE_WINDOW_SECONDS = 12 * 3600
#: How long after asking for a dish photo the next photo is taken as one. The
#: reminder goes out before dinner; a photo the next morning is a new import.
DISH_PHOTO_WINDOW_SECONDS = 6 * 3600
PHOTO_USAGE = "Send /photo and part of the recipe's name, then the photo: /photo mapo tofu"

#: Telegram will not hand a bot a file larger than this.
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

NO_LLM = (
    "Reading {what} needs the Anthropic API: MONICA_ANTHROPIC_API_KEY is not set on the server."
)

NOTE_USAGE = "To add a note: /note <part of the recipe's title>: <your note>"
EDIT_USAGE = (
    "While a plan waits for approval, tell me what to change: \"add 2 lemons\", "
    "\"remove the cilantro\", \"we have rice\", \"swap tuesday\", "
    "\"swap tuesday for japchae\"."
)
#: A question about the list stays open this long; the answer is read
#: together with the message that raised it.
CLARIFY_WINDOW_SECONDS = 30 * 60

_DAY_WORDS = {
    "mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5, "sun": 6, "sunday": 6,
}
_SWAP = re.compile(r"^\s*/?swap(?:@\w+)?\b(.*)$", re.IGNORECASE | re.DOTALL)
_FILLER = {"a", "the", "one", "meal", "dinner", "something", "on", "out", "please"}


def _title_words(text: str) -> str:
    """Everything after "swap", minus filler words - for matching a whole title."""
    match = _SWAP.match(text or "")
    words = re.findall(r"[\w'-]+", match.group(1).lower()) if match else []
    return " ".join(w for w in words if w not in _FILLER and w not in _DAY_WORDS)


def parse_swap(text: str) -> tuple[int | None, str | None, str | None] | None:
    """(weekday, the meal named, the replacement named), or None if the message
    is not a swap at all.

    "swap tuesday for japchae" -> (1, None, "japchae"); "swap the tostadas" ->
    (None, "tostadas", None); "swap a meal" -> (None, None, None). The weekday
    is 0 for Monday; the caller places it in the plan's week.
    """
    match = _SWAP.match(text or "")
    if not match:
        return None
    rest = match.group(1).strip().lower()
    parts = re.split(r"\b(?:for|with|to)\b", rest, maxsplit=1)
    head, recipe = parts[0], parts[1] if len(parts) > 1 else ""
    weekday = None
    named = []
    for word in re.findall(r"[\w'-]+", head):
        if word in _DAY_WORDS:
            weekday = _DAY_WORDS[word]
        elif word not in _FILLER:
            named.append(word)
    recipe = " ".join(w for w in re.findall(r"[\w'-]+", recipe) if w not in _FILLER)
    return weekday, (" ".join(named) or None) if weekday is None else None, recipe or None

#: Every command: (name, method, menu description). The one list behind the
#: handlers, /help and Telegram's "/" menu, so a new command cannot be missing
#: from any of them.
COMMANDS = (
    ("plan", "cmd_plan", "Plan next week, or show the plan waiting for approval"),
    ("swap", "cmd_swap", "Swap one meal: /swap, /swap tuesday, /swap tuesday for <title words>"),
    ("note", "cmd_note", "Add a note to a recipe: /note <title words>: <note>"),
    ("photo", "cmd_photo", "Set a recipe's gallery photo: /photo <title words>, then send it"),
    ("nyt", "cmd_nyt", "Pull in NYT Cooking notes and list recipes not yet imported"),
    ("status", "cmd_status", "Whether a planning run is in progress"),
    ("help", "cmd_help", "List these commands"),
    ("start", "cmd_start", "Introduction and command list"),
)


def help_text() -> str:
    lines = [f"/{name} - {description}" for name, _, description in COMMANDS]
    lines += [
        "",
        "Send a recipe link, a photo or a PDF to import a recipe.",
        'While a plan waits for approval, message changes to the list: "add 2 lemons", "we have rice".',
        "On cook nights Monica asks after dinner whether you made it, and takes a note.",
        "A dish with no gallery photo gets a reminder before dinner to snap one.",
    ]
    return "\n".join(lines)


def next_sunday(today: date | None = None) -> date:
    today = today or date.today()
    # weekday(): Mon=0 .. Sun=6. Always the *next* Sunday, never today.
    return today + timedelta(days=(6 - today.weekday()) % 7 or 7)


class MonicaBot:
    def __init__(
        self,
        *,
        token: str,
        allowed_chat_ids: list[int],
        orchestrator,
        recipes,
        llm=None,
        nyt_cookie: str | None = None,
        nyt_collection_id: int | None = None,
        runner=None,
        plans=None,
    ) -> None:
        self._token = token
        self._allowed = set(allowed_chat_ids)
        self._orchestrator = orchestrator
        self._recipes = recipes
        self._llm = llm
        self._nyt_cookie = nyt_cookie
        self._nyt_collection_id = nyt_collection_id
        #: `monica.runner.Runner`; /plan needs it so a manual plan cannot
        #: replace one waiting for approval.
        self._runner = runner
        #: PlanRepository, to mark a confirmed cook on the week's plan.
        self._plans = plans
        #: chat id -> (recipe id, title, monotonic time asked): the next text
        #: message in that chat is a note for that recipe.
        self._awaiting_note: dict[int, tuple[str, str, float]] = {}
        #: /note choices waiting for a tap: token -> (recipe id, title, note or None).
        self._note_choices: dict[str, tuple[str, str, str | None]] = {}
        #: One NYT sync at a time; a second tap while one runs would race it.
        self._nyt_running = False
        #: Recipes parsed but not yet confirmed, keyed by a short token.
        self._staging: dict[str, Any] = {}
        #: Staged recipes that would replace one already in the library.
        self._replacing: set[str] = set()
        #: The photo from a staged PDF, set as the Notion cover on Save.
        self._covers: dict[str, tuple[bytes, str, str]] = {}
        #: The photo a staged recipe was read from, kept on its Notion page.
        self._originals: dict[str, tuple[bytes, str, str]] = {}
        #: Library recipes the near-duplicate check named for a staged one:
        #: (id, title), in the order of their Replace buttons.
        self._similar: dict[str, list[tuple[str, str]]] = {}
        #: Chat -> (recipe id, title, when): the next photo is of this dish.
        self._awaiting_dish: dict[int, tuple[str, str, float]] = {}
        #: Button token -> (recipe id, title) for "Add a photo of the dish".
        self._dish_choices: dict[str, tuple[str, str]] = {}
        #: Chat to notify when the graph reaches the approval node.
        self._approval_chat: int | None = None
        #: List edits read back and waiting for Apply: token -> (week, edits).
        self._edits: dict[str, tuple[date, list[GroceryEdit]]] = {}
        #: chat id -> (the message that raised a question, monotonic time asked).
        self._clarifying: dict[int, tuple[str, float]] = {}

    # -- wiring ----------------------------------------------------------

    def build(self) -> Application:
        app = Application.builder().token(self._token).post_init(self.register_commands).build()
        for name, method, _ in COMMANDS:
            app.add_handler(CommandHandler(name, getattr(self, method)))
        app.add_handler(MessageHandler(filters.Regex(URL_PATTERN), self.on_url))
        app.add_handler(MessageHandler(filters.PHOTO, self.on_photo))
        app.add_handler(MessageHandler(filters.Document.ALL, self.on_document))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_error_handler(self.on_error)
        return app

    async def register_commands(self, app: Application) -> None:
        """Fill Telegram's "/" menu, for the allowed chats only.

        A menu set for everyone would show any stranger what the bot does, when
        an unknown chat is meant to get nothing at all. A failure here costs
        only the menu, so it is logged rather than stopping the bot.
        """
        commands = [BotCommand(name, description) for name, _, description in COMMANDS]
        for chat in self._allowed:
            try:
                await app.bot.set_my_commands(commands, scope=BotCommandScopeChat(chat))
            except Exception:
                log.exception("could not set the command menu for chat %s", chat)

    def run(self) -> None:
        self.build().run_polling()

    async def on_error(self, update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Anything a handler did not catch. Without this the exception reached
        only the log, and the chat sat on "Reading that recipe..." forever."""
        log.error("unhandled error", exc_info=ctx.error)
        chat = getattr(update, "effective_chat", None)
        if chat is None or chat.id not in self._allowed:
            return
        try:
            # Plain text: the error itself may be what broke the formatting.
            await ctx.bot.send_message(chat_id=chat.id, text=f"Something went wrong: {ctx.error}")
        except Exception:  # the report itself failed; the log has it
            log.exception("could not report the error to the chat")

    # -- guards ----------------------------------------------------------

    def _authorized(self, update: Update) -> bool:
        chat = update.effective_chat
        if chat is None or chat.id not in self._allowed:
            log.warning("rejected message from unauthorized chat %s", chat.id if chat else "?")
            return False
        return True

    # -- commands --------------------------------------------------------

    async def cmd_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        self._approval_chat = update.effective_chat.id
        await update.message.reply_text("Hi, I'm Monica - I plan the week's dinners.\n\n" + help_text())

    async def cmd_help(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        await update.message.reply_text(help_text())

    async def cmd_plan(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        self._approval_chat = update.effective_chat.id

        # The runner's clock is in the household's timezone; the server's is
        # usually UTC, which is already Sunday on a Saturday evening.
        week = next_sunday(self._runner.clock() if self._runner else None)
        if ctx.args:
            try:
                week = date.fromisoformat(ctx.args[0])
            except ValueError:
                await update.message.reply_text("Date must be YYYY-MM-DD.")
                return

        if self._runner is None:
            await update.message.reply_text("Planning is not wired on this bot; see scripts/run_monica.py.")
            return

        await update.message.reply_text(f"Planning week of {week:%b %-d}...")
        # Planning reads Notion and takes a while; keep the bot responsive.
        outcome = await asyncio.to_thread(self._runner.plan, week)
        chat = update.effective_chat.id
        if outcome.kind == "planned":
            await self._send_approval(chat, ctx, outcome.state, week)
        elif outcome.kind == "waiting":
            await update.message.reply_text(
                f"The week of {week:%b %-d} is already waiting for approval. Here it is again:"
            )
            await self._send_approval(chat, ctx, outcome.state, week)
        elif outcome.kind == "approved":
            await update.message.reply_text(f"The week of {week:%b %-d} is already approved.")
        # blocked and failed: the runner has already sent the reason and the fix.

    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        snapshot = self._orchestrator.state(next_sunday())
        pending = getattr(snapshot, "next", None)
        await update.message.reply_text(
            f"Next node: {pending or 'idle'}" if pending else "No run in progress."
        )

    async def cmd_nyt(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        if not self._nyt_cookie:
            await update.message.reply_text(
                "NYT Cooking is not set up: MONICA_NYT_COOKIE is empty on the server."
            )
            return
        if self._nyt_running:
            await update.message.reply_text("An NYT sync is already running.")
            return

        from ...ingestion.nyt import NotAuthenticated, NytCookingClient
        from ...ingestion.nyt_sync import messages, sync_notes

        def run():
            with NytCookingClient(self._nyt_cookie) as nyt:
                return sync_notes(self._recipes, nyt, collection_id=self._nyt_collection_id)

        self._nyt_running = True
        await update.message.reply_text("Checking NYT Cooking for new notes and recipes...")
        try:
            # Reading the library from Notion takes a while; keep the bot responsive.
            report = await asyncio.to_thread(run)
        except NotAuthenticated as exc:
            await update.message.reply_text(f"NYT sync did not run: {exc}")
            return
        except Exception as exc:  # report, never crash the bot
            log.exception("nyt sync failed")
            await update.message.reply_text(f"NYT sync failed: {exc}")
            return
        finally:
            self._nyt_running = False
        # Dozens of recipe links would otherwise each unfurl into a preview card.
        quiet = LinkPreviewOptions(is_disabled=True)
        for message in messages(report):
            await update.message.reply_text(
                message.text,
                link_preview_options=quiet,
                reply_markup=(
                    kb.nyt_import_keyboard(message.importable, import_all=message.import_all)
                    if message.importable else None
                ),
            )

    async def _import_all_nyt(self, query, step: str) -> None:
        """Import every missing On Rotation recipe after one confirmation.

        One tap writes dozens of Notion pages, so it asks once - in place of
        reviewing each recipe, not in addition to it.
        """
        reply = query.message.reply_text
        if step == "ask":
            await reply(
                "Import every On Rotation recipe not yet in Monica, without reviewing each? "
                "Recipes NYT will not return, or that come back without ingredients or "
                "steps, are skipped and listed.",
                reply_markup=kb.nyt_import_all_confirm_keyboard(),
            )
            return
        if step != "go":
            await query.edit_message_text("Cancelled - nothing imported.")
            return
        if not self._nyt_cookie or self._nyt_collection_id is None:
            await query.edit_message_text(
                "NYT Cooking is not set up: MONICA_NYT_COOKIE and MONICA_NYT_COLLECTION_ID "
                "must both be set on the server."
            )
            return
        if self._nyt_running:
            await query.edit_message_text("An NYT sync or import is already running.")
            return

        from ...ingestion.nyt import NytCookingClient
        from ...ingestion.nyt_sync import bulk_summary, import_missing

        def run():
            with NytCookingClient(self._nyt_cookie) as nyt:
                return import_missing(self._recipes, nyt, self._nyt_collection_id)

        self._nyt_running = True
        await query.edit_message_text(
            "Importing every missing recipe - a few seconds each. I will report when done."
        )
        try:
            report = await asyncio.to_thread(run)
        except Exception as exc:  # report, never crash the bot
            log.exception("nyt bulk import failed")
            await reply(f"Import all failed before finishing: {exc}. Run /nyt to see what landed.")
            return
        finally:
            self._nyt_running = False
        await reply(bulk_summary(report), link_preview_options=LinkPreviewOptions(is_disabled=True))

    async def _stage_nyt(self, reply, recipe_id: str) -> None:
        """Read one recipe from the user's NYT account and stage it for Save.

        Used by the Import buttons and by a pasted NYT link. The page itself is
        never fetched - NYT asks AI crawlers not to, and the API is exact.
        """
        if not self._nyt_cookie:
            await reply("NYT Cooking is not set up: MONICA_NYT_COOKIE is empty on the server.")
            return

        from ...ingestion.nyt import NotAuthenticated, NytCookingClient, RecipeUnavailable
        from ...ingestion.nyt_import import ingest_nyt

        def run():
            with NytCookingClient(self._nyt_cookie) as nyt:
                return ingest_nyt(nyt, recipe_id)

        try:
            result = await asyncio.to_thread(run)
        except NotAuthenticated as exc:
            await reply(f"Could not import: {exc}. Paste a fresh NYT-S cookie into "
                        "MONICA_NYT_COOKIE on the server.")
            return
        except RecipeUnavailable as exc:
            await reply(f"NYT would not give me recipe {recipe_id}: {exc}")
            return
        except Exception as exc:  # report, never crash the bot
            log.exception("nyt import failed for %s", recipe_id)
            await reply(f"Importing recipe {recipe_id} failed: {exc}")
            return

        await self._stage(reply, result)

    # -- notes and cooks -------------------------------------------------

    def _today(self) -> date:
        # The household's timezone, not the server's (usually UTC, which is
        # already tomorrow by the time dinner is over).
        return self._runner.clock() if self._runner else date.today()

    async def cmd_note(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/note <part of a title>: <note>. Without a note, asks for one."""
        if not self._authorized(update):
            return
        # The raw text, not ctx.args: args are split on whitespace and would
        # lose the note's line breaks.
        parts = (update.message.text or "").split(maxsplit=1)
        query, _, text = (parts[1] if len(parts) > 1 else "").partition(":")
        if not query.strip():
            await update.message.reply_text(NOTE_USAGE)
            return

        # Titles only: the full library is a request per page, half a minute.
        library = await asyncio.to_thread(self._recipes.recipe_index)
        matches = cooked.match_recipes(library, query)
        if not matches:
            await update.message.reply_text(
                f"No recipe title has all of: {query.strip()}. {NOTE_USAGE}"
            )
            return
        if len(matches) > cooked.MAX_MATCHES:
            sample = "\n".join(f"  \N{BULLET} {r.title}" for r in matches[:5])
            await update.message.reply_text(
                f"{len(matches)} recipes match {query.strip()!r} - add a word or two.\n{sample}"
            )
            return

        note = text.strip() or None
        group = secrets.token_hex(3)
        choices = []
        for i, recipe in enumerate(matches):
            token = f"{group}{i}"
            self._note_choices[token] = (recipe.id, recipe.title, note)
            choices.append((token, recipe.title))

        if len(matches) == 1 and note is None:
            self._note_choices.pop(choices[0][0])
            self._await_note(update.effective_chat.id, matches[0].id, matches[0].title)
            await update.message.reply_text(
                f"Send the note for {render._b(matches[0].title)}.", parse_mode=ParseMode.HTML
            )
            return
        if len(matches) == 1:
            prompt = f"Add this note to {render._b(matches[0].title)}?\n{render._i(note)}"
        else:
            prompt = "Which recipe?" + (f"\n{render._i(note)}" if note else "")
        await update.message.reply_text(
            prompt,
            parse_mode=ParseMode.HTML,
            reply_markup=kb.note_target_keyboard(choices, group, save=note is not None),
        )

    def _await_note(self, chat_id: int, recipe_id: str, title: str) -> None:
        self._awaiting_note[chat_id] = (recipe_id, title, time.monotonic())

    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """A plain message: a note if one was just asked for, else a swap or a
        change to the list of a plan waiting for approval."""
        if not self._authorized(update):
            return
        chat = update.effective_chat.id
        text = update.message.text or ""
        waiting = self._awaiting_note.pop(chat, None)
        if waiting is not None and time.monotonic() - waiting[2] <= NOTE_WINDOW_SECONDS:
            recipe_id, title, _ = waiting
            await self._save_note(update.message.reply_text, recipe_id, title, text)
            return

        if parse_swap(text) is not None:
            await self._swap_from_text(update.message.reply_text, chat, text)
            return

        week = await asyncio.to_thread(self._waiting_week)
        if week is None:
            await update.message.reply_text(f"{NOTE_USAGE}\n\n{EDIT_USAGE}")
            return
        await self._edit_list(update.message.reply_text, chat, week, text)

    # -- changing a waiting plan -------------------------------------------

    def _waiting_week(self) -> date | None:
        """The week whose plan is waiting for approval: next week's, or - on a
        Sunday morning before the first order - this one's."""
        today = self._today()
        for week in (next_sunday(today), next_sunday(today) - timedelta(days=7)):
            snapshot = self._orchestrator.state(week)
            if "approval_gate" in (getattr(snapshot, "next", None) or ()):
                return week
        return None

    def _waiting_values(self, week: date) -> dict:
        return getattr(self._orchestrator.state(week), "values", {}) or {}

    async def cmd_swap(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        await self._swap_from_text(
            update.message.reply_text, update.effective_chat.id, update.message.text or "/swap"
        )

    async def _swap_from_text(self, send, chat_id: int, text: str) -> None:
        weekday, named, query = parse_swap(text) or (None, None, None)
        week = await asyncio.to_thread(self._waiting_week)
        if week is None:
            await send("No plan is waiting for approval, so there is nothing to swap.")
            return
        values = await asyncio.to_thread(self._waiting_values, week)
        plan: MealPlan | None = values.get("plan")
        if plan is None or not plan.cook_sessions:
            await send("Nothing is cooked this week, so there is nothing to swap.")
            return

        cooks = self._cooks(plan, values)
        # "with" and "for" are in plenty of titles: "swap roasted sausages
        # with chickpeas" names one meal, it does not ask for chickpeas.
        whole = _title_words(text)
        if weekday is None and whole:
            hits = [d for d, title in cooks if all(w in title.lower() for w in whole.split())]
            if len(hits) == 1:
                named, query = whole, None

        day = None
        if weekday is not None:
            day = next(d for d in plan.week_days if d.weekday() == weekday)
        elif named:
            # The meal by its title: "swap the tostadas".
            words = named.split()
            hits = [d for d, title in cooks if all(w in title.lower() for w in words)]
            if len(hits) != 1:
                await send(
                    f"Which meal? Nothing this week is called {named!r}." if not hits
                    else f"More than one meal matches {named!r}.",
                    reply_markup=kb.swap_keyboard(week, cooks),
                )
                return
            day = hits[0]
        if day is None:
            if query:
                await send(f"Which day should {query} go on? For example: swap tuesday for {query}")
                return
            await send("Which meal?", reply_markup=kb.swap_keyboard(week, cooks))
            return

        session = plan.session_for(day)
        if session is None:
            await send(f"Nothing is cooked or reheated on {day:%A}, so there is nothing to swap.")
            return

        recipe_id = None
        if query:
            # Only what can be planned this week: the candidates already
            # passed the dietary rules and the calendar.
            matches = cooked.match_recipes(values.get("candidate_recipes", []), query)
            if not matches:
                await send(
                    f"No recipe that can be planned this week has all of: {query}. "
                    "It may be ruled out this week, or not in the library."
                )
                return
            if len(matches) > 1:
                sample = "\n".join(f"  \N{BULLET} {r.title}" for r in matches[:5])
                await send(f"{len(matches)} recipes match {query!r} - add a word or two.\n{sample}")
                return
            recipe_id = matches[0].id
            if recipe_id == session.recipe_id:
                await send(f"{matches[0].title} is already {day:%A}'s dinner.")
                return

        await self._revise(
            send, chat_id, week,
            ApprovalDecision(approved=False, decided_at=self._today(),
                             swap=SwapRequest(day=day, recipe_id=recipe_id)),
            f"Swapping {session.day:%A}'s dinner...",
        )

    @staticmethod
    def _cooks(plan: MealPlan, values: dict) -> list[tuple[date, str]]:
        lookup = recipe_lookup(values)
        return [
            (s.day, lookup[s.recipe_id].title if s.recipe_id in lookup else s.recipe_id)
            for s in plan.cook_sessions
        ]

    async def _revise(self, send, chat_id: int, week: date, decision: ApprovalDecision,
                      progress: str) -> None:
        """Resume with a change, and show the plan that comes back for approval."""
        await send(progress)
        state = await asyncio.to_thread(self._orchestrator.resume, week, decision)
        await self._send_approval(chat_id, None, state, week)

    async def _edit_list(self, send, chat_id: int, week: date, text: str) -> None:
        if self._llm is None:
            await send(NO_LLM.format(what="a change to the list"))
            return
        asked = self._clarifying.pop(chat_id, None)
        if asked and time.monotonic() - asked[1] <= CLARIFY_WINDOW_SECONDS:
            text = f"{asked[0]}\n(Their answer to your question: {text})"

        values = await asyncio.to_thread(self._waiting_values, week)
        grocery: GroceryList | None = values.get("grocery_list")
        if grocery is None:
            await send("There is no list for that week yet.")
            return
        try:
            parsed = await asyncio.to_thread(grocery_edits.parse, text, grocery, self._llm)
        except Exception as exc:  # report, never crash the bot
            log.exception("reading a list edit failed")
            await send(f"Could not read that as a change to the list: {exc}")
            return

        if parsed.clarify:
            self._clarifying[chat_id] = (text, time.monotonic())
            await send(parsed.clarify)
            return
        if not parsed.edits:
            if parsed.not_on_list:
                await send(f"Not on the list: {', '.join(parsed.not_on_list)}. Nothing to change.")
            else:
                await send(f"I could not find a change to the list in that.\n\n{EDIT_USAGE}")
            return

        token = secrets.token_hex(4)
        self._edits[token] = (week, parsed.edits)
        await send(
            render.render_edits(parsed.edits, grocery.orders, parsed.not_on_list),
            parse_mode=ParseMode.HTML,
            reply_markup=kb.edits_keyboard(token),
        )

    async def _save_note(self, send, recipe_id: str, title: str, text: str) -> None:
        if not text.strip():
            await send("That note was empty - nothing saved.")
            return
        try:
            saved = await asyncio.to_thread(
                cooked.save_note, self._recipes, recipe_id, text, self._today()
            )
        except Exception as exc:  # report, never crash the bot
            log.exception("saving a note on %s failed", recipe_id)
            await send(f"Could not save the note on {title}: {exc}")
            return
        if saved is None:
            await send(f"{title} is no longer in the recipe library - note not saved.")
            return
        await send(
            f"Added to {render._b(title)}:\n{render._i(text.strip())}", parse_mode=ParseMode.HTML
        )

    async def send_cook_checks(self, bot) -> None:
        """For the evening job: ask about each cook planned for today.

        Nothing is sent on a leftover or flex night, or without an approved plan.
        """
        try:
            cooks = await asyncio.to_thread(cooked.cooks_on, self._orchestrator, self._today())
        except Exception as exc:
            log.exception("reading tonight's dinner failed")
            for chat in self._allowed:
                await bot.send_message(chat_id=chat, text=f"Could not check tonight's dinner: {exc}")
            return
        for chat in self._allowed:
            for cook in cooks:
                await bot.send_message(
                    chat_id=chat,
                    text=f"Did you make {render._b(cook.title)} tonight?",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb.cooked_keyboard(cook.key),
                )

    async def _on_cooked(self, query, made: bool, key: str) -> None:
        if not made:
            await query.edit_message_text("OK - not logged.")
            return
        cook = await asyncio.to_thread(cooked.find_cook, self._orchestrator, key)
        if cook is None:
            await query.edit_message_text("That meal is no longer in an approved plan - nothing logged.")
            return
        # Buttons off first, so a second tap has nothing to press.
        await query.edit_message_text(f"Logging {cook.title}...")
        try:
            result = await asyncio.to_thread(cooked.record_made, self._recipes, self._plans, cook)
        except Exception as exc:  # report, never crash the bot
            log.exception("logging the cook of %s failed", cook.recipe_id)
            await query.edit_message_text(f"Could not log {cook.title}: {exc}")
            return

        if result.already:
            lines = [f"{render._b(cook.title)} was already logged for this week."]
        else:
            count = f" - {result.times_cooked} times now" if result.times_cooked else ""
            lines = [f"Logged {render._b(cook.title)} as cooked{render._e(count)}."]
        if result.week_problem:
            lines.append(render._i(f"Not marked on the week's plan: {result.week_problem}"))
        lines += ["", "Any notes for next time? Send them as a message."]
        self._await_note(query.message.chat_id, cook.recipe_id, cook.title)
        if await self._without_photo([cook]):
            lines.append("Took a photo? Send it and it goes in the gallery.")
            self._await_dish_photo(query.message.chat_id, cook.recipe_id, cook.title)
        await query.edit_message_text(
            "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb.no_notes_keyboard()
        )

    async def _on_note_target(self, query, token: str) -> None:
        choice = self._note_choices.get(token)
        group = token[:-1]
        for other in [t for t in self._note_choices if t[:-1] == group]:
            self._note_choices.pop(other)
        if choice is None:
            await query.edit_message_text("That choice has expired - send /note again.")
            return
        recipe_id, title, note = choice
        if note is None:
            self._await_note(query.message.chat_id, recipe_id, title)
            await query.edit_message_text(
                f"Send the note for {render._b(title)}.", parse_mode=ParseMode.HTML
            )
            return
        await self._save_note(query.edit_message_text, recipe_id, title, note)

    # -- ingestion -------------------------------------------------------

    async def on_url(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        import re

        from ...ingestion.web import ingest_url

        match = re.search(URL_PATTERN, update.message.text or "")
        if not match:
            return

        from ...ingestion.nyt import recipe_id_from_url

        nyt_id = recipe_id_from_url(match.group()) if "cooking.nytimes.com" in match.group() else None
        if nyt_id:
            await update.message.reply_text("Reading that recipe from your NYT account...")
            await self._stage_nyt(update.message.reply_text, nyt_id)
            return
        await update.message.reply_text("Reading that recipe...")

        try:
            result = await asyncio.to_thread(ingest_url, match.group(), llm=self._llm)
        except Exception as exc:  # report, never crash the bot
            log.exception("parsing %s failed", match.group())
            hint = (
                " Print the page to PDF in your browser and send me the PDF."
                if self._llm is not None else ""
            )
            await update.message.reply_text(f"Could not parse that page: {exc}.{hint}")
            return
        await self._stage(update.message.reply_text, result)

    async def on_photo(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """A photo: of tonight's dinner when one was just asked for, else a
        recipe to import."""
        if not self._authorized(update):
            return
        chat = update.effective_chat.id
        waiting = self._awaiting_dish.pop(chat, None)
        if waiting is not None and time.monotonic() - waiting[2] > DISH_PHOTO_WINDOW_SECONDS:
            waiting = None
        if waiting is None and self._llm is None:
            await update.message.reply_text(NO_LLM.format(what="a photo"))
            return

        photo = update.message.photo[-1]  # highest resolution
        file = await ctx.bot.get_file(photo.file_id)
        image_bytes = bytes(await file.download_as_bytearray())

        if waiting is not None:
            recipe_id, title, _ = waiting
            await self._save_dish_photo(update.message.reply_text, chat, recipe_id, title, image_bytes)
            return

        from ...ingestion.vision import ingest_image

        await update.message.reply_text("Reading that photo...")
        try:
            result = await asyncio.to_thread(
                ingest_image, image_bytes, llm=self._llm, title_hint=update.message.caption or None
            )
        except Exception as exc:  # report, never crash the bot
            log.exception("reading a photo failed")
            await update.message.reply_text(f"Could not read that image: {exc}")
            return
        await self._stage(update.message.reply_text, result,
                          original=(image_bytes, "recipe-photo.jpg", "image/jpeg"))

    async def on_document(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """A recipe PDF - typically a page printed from the browser, which keeps
        its text, so quantities are exact characters rather than an OCR guess."""
        if not self._authorized(update):
            return
        doc = update.message.document
        name = doc.file_name or "recipe.pdf"
        if doc.mime_type != "application/pdf" and not name.lower().endswith(".pdf"):
            await update.message.reply_text(
                "I can import a recipe from a PDF, a photo or a link - not from that kind of file."
            )
            return
        if self._llm is None:
            await update.message.reply_text(NO_LLM.format(what="a PDF"))
            return
        if doc.file_size and doc.file_size > MAX_DOWNLOAD_BYTES:
            await update.message.reply_text(
                f"That PDF is {doc.file_size // (1024 * 1024)} MB; Telegram only lets me fetch "
                "files up to 20 MB. Print just the recipe pages."
            )
            return

        await update.message.reply_text("Reading that PDF...")
        try:
            file = await ctx.bot.get_file(doc.file_id)
            data = bytes(await file.download_as_bytearray())
            prepared = await asyncio.to_thread(
                _prepare_pdf_bytes, data, name, self._llm, update.message.caption or None
            )
        except Exception as exc:  # report, never crash the bot
            log.exception("reading PDF %s failed", name)
            await update.message.reply_text(f"Could not read that PDF: {exc}")
            return
        await self._stage(update.message.reply_text, prepared.result, cover=prepared.cover)

    async def _stage(self, reply, result, *, cover=None, original=None) -> None:
        """Hold a parsed recipe for Save.

        One already in the library (same id) is offered as Replace instead:
        a plain save would rewrite every property from the parsed copy - Times
        Cooked, your rating, anything edited in Notion - so Replace writes only
        what the source owns (`refresh_from_source`). One that only looks like
        a saved recipe is offered, with the match named and the button reading
        "Save anyway".
        """
        from ...ingestion.duplicates import find_similar

        try:
            library = await asyncio.to_thread(self._recipes.recipe_index)
        except Exception as exc:  # report, never crash the bot
            log.exception("reading the recipe index failed")
            await reply(f"Could not check whether {result.recipe.title} is already saved: {exc}")
            return
        existing = next((r for r in library if r.id == result.recipe.id), None)
        token = result.recipe.id[:40]
        self._staging[token] = result
        if cover:
            self._covers[token] = cover
        else:
            self._covers.pop(token, None)
        if original:
            self._originals[token] = original
        else:
            self._originals.pop(token, None)

        if existing is not None:
            self._replacing.add(token)
            await reply(
                render.render_already_saved(existing.title) + "\n\n" + render.render_ingestion(result),
                parse_mode=ParseMode.HTML,
                reply_markup=kb.replace_keyboard(token),
            )
            return
        self._replacing.discard(token)

        similar = find_similar(result.recipe, library)
        self._similar[token] = [(s.id, s.title) for s in similar]
        text = render.render_ingestion(result)
        if similar:
            text = render.render_similar(similar) + "\n\n" + text
        await reply(text, parse_mode=ParseMode.HTML, reply_markup=self._staged_keyboard(token))

    def _staged_keyboard(self, token: str):
        if token in self._replacing:
            return kb.replace_keyboard(token)
        return kb.ingestion_keyboard(token, similar=[title for _, title in self._similar.get(token, [])])

    def _unstage(self, token: str):
        """Forget a staged recipe. Returns what was held, for putting back."""
        held = (self._staging.pop(token, None), self._covers.pop(token, None),
                self._originals.pop(token, None), self._similar.pop(token, None),
                token in self._replacing)
        self._replacing.discard(token)
        return held

    def _restage(self, token: str, held) -> None:
        result, cover, original, similar, replacing = held
        self._staging[token] = result
        for store, value in ((self._covers, cover), (self._originals, original), (self._similar, similar)):
            if value:
                store[token] = value
        if replacing:
            self._replacing.add(token)

    async def _replace_staged(self, query, key: str) -> None:
        """Refresh a saved recipe from the staged copy, keeping the household's edits.

        `key` is the staging token, or "token.N" to replace the Nth recipe the
        near-duplicate check named - a re-import whose title came out
        differently, so its id does not match. The cover is left alone: the
        recipe already has one, and it may be the household's own photo.
        """
        token, _, index = key.partition(".")
        held = self._unstage(token)
        result, _, original, similar, _ = held
        if result is None:
            await query.edit_message_text("That recipe is no longer staged.")
            return
        recipe = result.recipe
        if index:
            try:
                target_id, _ = (similar or [])[int(index)]
            except (ValueError, IndexError):
                await query.edit_message_text("That choice has expired - send the recipe again.")
                return
            recipe = recipe.model_copy(update={"id": target_id})
        await query.edit_message_text(f"Updating {recipe.title}...")
        try:
            updated = await asyncio.to_thread(self._recipes.refresh_from_source, recipe)
        except Exception as exc:  # report, never crash the bot
            log.exception("replacing %s failed", recipe.id)
            self._restage(token, held)
            await query.edit_message_text(
                f"Could not update {recipe.title}: {exc}",
                reply_markup=self._staged_keyboard(token),
            )
            return
        if updated is None:
            await query.edit_message_text(
                f"{result.recipe.title} is no longer in the library. Send it again to save it as new."
            )
            return
        text = render.render_replaced(updated.title)
        text += await self._attach_original(updated.notion_page_id, original)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML)

    async def _attach_original(self, page_id, original) -> str:
        """Put the photo a recipe was read from on its page. Returns a note for
        the reply when that failed - the recipe itself is saved either way."""
        attach = getattr(self._recipes, "attach_original", None)
        if not (original and page_id and attach):
            return ""
        if await asyncio.to_thread(attach, page_id, *original):
            return ""
        return " " + render._i("(the original photo could not be added to its page - keep it, "
                               "it has the method)")

    async def _save_staged(self, query, key: str) -> None:
        if key in self._replacing:
            # A stale Save button from before the recipe was saved: never upsert over it.
            await self._replace_staged(query, key)
            return
        held = self._unstage(key)
        result, cover, original, _, _ = held
        if result is None:
            await query.edit_message_text("That recipe is no longer staged.")
            return
        await query.edit_message_text(f"Saving {result.recipe.title}...")
        try:
            saved = await asyncio.to_thread(self._recipes.upsert_recipe, result.recipe)
        except Exception as exc:  # report, never crash the bot
            log.exception("saving %s failed", result.recipe.id)
            # Staged again, so Save can simply be tapped once more.
            self._restage(key, held)
            await query.edit_message_text(
                f"Could not save {result.recipe.title}: {exc}",
                reply_markup=self._staged_keyboard(key),
            )
            return

        text = render.render_saved(saved.title)
        set_cover = getattr(self._recipes, "set_cover_from_bytes", None)
        if (
            cover and saved.notion_page_id and set_cover
            and not await asyncio.to_thread(set_cover, saved.notion_page_id, *cover)
        ):
            text += " " + render._i("(the photo could not be set as its cover)")
        text += await self._attach_original(saved.notion_page_id, original)
        # Only a site's photo of the dish counts as one; a page of print does not.
        has_photo = bool(cover or saved.cover_image_url)
        token = self._offer_dish_photo(saved.id, saved.title)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML,
            reply_markup=kb.dish_photo_keyboard(
                [(token, saved.title)],
                label="Use my own photo of the dish" if has_photo else "Add a photo of the dish",
            ),
        )

    # -- photos of the cooked dish ---------------------------------------

    def _offer_dish_photo(self, recipe_id: str, title: str) -> str:
        """A token for a button that asks for a photo of this dish."""
        token = secrets.token_hex(4)
        self._dish_choices[token] = (recipe_id, title)
        return token

    def _await_dish_photo(self, chat_id: int, recipe_id: str, title: str) -> None:
        self._awaiting_dish[chat_id] = (recipe_id, title, time.monotonic())

    async def _on_dish_photo_choice(self, query, token: str) -> None:
        choice = self._dish_choices.pop(token, None)
        if choice is None:
            await query.edit_message_text("That has expired - send /photo with the recipe's name.")
            return
        recipe_id, title = choice
        self._await_dish_photo(query.message.chat_id, recipe_id, title)
        await query.message.reply_text(
            f"Send a photo of {render._b(title)} and it becomes its picture in the gallery.",
            parse_mode=ParseMode.HTML,
        )

    async def _save_dish_photo(self, reply, chat: int, recipe_id: str, title: str, data: bytes) -> None:
        setter = getattr(self._recipes, "set_dish_photo", None)
        if setter is None:
            await reply("Dish photos need the Notion library; nothing was saved.")
            return
        try:
            ok = await asyncio.to_thread(setter, recipe_id, data, "dish.jpg", "image/jpeg")
        except Exception as exc:  # report, never crash the bot
            log.exception("setting the dish photo of %s failed", recipe_id)
            ok, problem = False, str(exc)
        else:
            problem = "Notion did not take the upload"
        if ok is None:
            await reply(f"{title} is no longer in the recipe library - photo not saved.")
        elif ok:
            await reply(
                f"\N{CAMERA} That is now the gallery photo for {render._b(title)}.\n"
                + render._i("Meant to import a recipe from that photo? Send it again."),
                parse_mode=ParseMode.HTML,
            )
        else:
            await reply(f"Could not set the photo for {title}: {problem}. Send it again to retry.")
            self._await_dish_photo(chat, recipe_id, title)

    async def cmd_photo(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/photo <title words>: the next photo becomes that recipe's gallery picture."""
        if not self._authorized(update):
            return
        parts = (update.message.text or "").split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else ""
        if not query:
            await update.message.reply_text(PHOTO_USAGE)
            return
        library = await asyncio.to_thread(self._recipes.recipe_index)
        matches = cooked.match_recipes(library, query)
        if not matches:
            await update.message.reply_text(f"No recipe title has all of: {query}. {PHOTO_USAGE}")
            return
        if len(matches) > cooked.MAX_MATCHES:
            await update.message.reply_text(f"{len(matches)} recipes match {query!r} - add a word or two.")
            return
        if len(matches) == 1:
            self._await_dish_photo(update.effective_chat.id, matches[0].id, matches[0].title)
            await update.message.reply_text(
                f"Send a photo of {render._b(matches[0].title)}.", parse_mode=ParseMode.HTML
            )
            return
        choices = [(self._offer_dish_photo(r.id, r.title), r.title) for r in matches]
        await update.message.reply_text("Which recipe is the photo for?",
                                        reply_markup=kb.dish_photo_keyboard(choices))

    async def _without_photo(self, cooks) -> list:
        """The cooks whose recipe has no gallery picture yet."""
        try:
            library = await asyncio.to_thread(self._recipes.recipe_index)
        except Exception:
            log.exception("reading the recipe index for dish photos failed")
            return []
        pictured = {r.id for r in library if r.has_cover}
        return [c for c in cooks if c.recipe_id not in pictured]

    async def send_dish_photo_reminders(self, bot) -> None:
        """For the late-afternoon job: on a cook night, ask for a photo of a
        dish that has none in the gallery yet - before dinner, while it still
        looks like something."""
        try:
            cooks = await asyncio.to_thread(cooked.cooks_on, self._orchestrator, self._today())
        except Exception:
            log.exception("reading tonight's dinner for the photo reminder failed")
            return
        missing = await self._without_photo(cooks)
        if not missing:
            return
        cook = missing[0]  # one photo a night is plenty
        for chat in self._allowed:
            self._await_dish_photo(chat, cook.recipe_id, cook.title)
            await bot.send_message(
                chat_id=chat,
                text=(f"\N{CAMERA} {render._b(cook.title)} has no photo in the gallery yet. "
                      "Snap one before you eat and send it here."),
                parse_mode=ParseMode.HTML,
            )

    # -- callbacks -------------------------------------------------------

    async def on_callback(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        query = update.callback_query
        await query.answer()
        action, key = kb.decode(query.data or "")

        if action == kb.ACTION_CONFIRM_INGEST:
            await self._save_staged(query, key)
            return

        if action == kb.ACTION_DISH_PHOTO:
            await self._on_dish_photo_choice(query, key)
            return

        if action == kb.ACTION_REPLACE_INGEST:
            await self._replace_staged(query, key)
            return

        if action == kb.ACTION_IMPORT_NYT:
            # A new message, so the list keeps its buttons for the next import.
            await query.message.reply_text("Reading that recipe from your NYT account...")
            await self._stage_nyt(query.message.reply_text, key)
            return

        if action == kb.ACTION_IMPORT_ALL_NYT:
            await self._import_all_nyt(query, key)
            return

        if action in (kb.ACTION_COOKED, kb.ACTION_NOT_COOKED):
            await self._on_cooked(query, action == kb.ACTION_COOKED, key)
            return

        if action == kb.ACTION_NOTE_TARGET:
            await self._on_note_target(query, key)
            return

        if action == kb.ACTION_NOTE_CANCEL:
            for token in [t for t in self._note_choices if t[:-1] == key]:
                self._note_choices.pop(token)
            await query.edit_message_text("Cancelled - no note saved.")
            return

        if action == kb.ACTION_NO_NOTES:
            self._awaiting_note.pop(query.message.chat_id, None)
            await query.edit_message_reply_markup(reply_markup=None)
            return

        if action == kb.ACTION_DISCARD_INGEST:
            self._unstage(key)
            await query.edit_message_text("Discarded.")
            return

        if action in (kb.ACTION_APPROVE, kb.ACTION_REJECT):
            await self._resume(query, action, key)
            return

        if action in (kb.ACTION_SHOW_PLAN, kb.ACTION_SHOW_LIST):
            week = date.fromisoformat(key)
            snapshot = self._orchestrator.state(week)
            values = getattr(snapshot, "values", {}) or {}
            plan: MealPlan | None = values.get("plan")
            grocery: GroceryList | None = values.get("grocery_list")
            lookup = recipe_lookup(values)

            if action == kb.ACTION_SHOW_PLAN and plan:
                text = render.render_plan(plan, lookup)
            elif grocery:
                text = render.render_grocery(grocery)
            else:
                text = "Nothing to show yet."

            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb.approval_keyboard(week, can_swap=bool(plan and plan.cook_sessions)),
            )
            return

        if action == kb.ACTION_SWAP:
            week = date.fromisoformat(key)
            values = self._waiting_values(week)
            plan = values.get("plan")
            if plan is None or not plan.cook_sessions:
                await query.answer("Nothing is cooked this week, so there is nothing to swap.")
                return
            await query.edit_message_reply_markup(
                reply_markup=kb.swap_keyboard(week, self._cooks(plan, values))
            )
            return

        if action in (kb.ACTION_SWAP_DAY, kb.ACTION_SWAP_AUTO):
            week_key, _, day_key = key.partition(":")
            week = date.fromisoformat(week_key)
            if await asyncio.to_thread(self._waiting_week) != week:
                await query.edit_message_text("That plan is no longer waiting for approval.")
                return
            day = date.fromisoformat(day_key) if day_key else None
            await self._revise(
                query.edit_message_text, query.message.chat_id, week,
                ApprovalDecision(approved=False, decided_at=self._today(), swap=SwapRequest(day=day)),
                f"Swapping {day:%A}'s dinner..." if day else "Choosing a meal to swap...",
            )
            return

        if action == kb.ACTION_EDITS_CANCEL:
            self._edits.pop(key, None)
            await query.edit_message_text("Cancelled - the list is unchanged.")
            return

        if action == kb.ACTION_EDITS_APPLY:
            staged = self._edits.pop(key, None)
            if staged is None:
                await query.edit_message_text("Those changes have expired - send them again.")
                return
            week, edits = staged
            if await asyncio.to_thread(self._waiting_week) != week:
                await query.edit_message_text("That plan is no longer waiting for approval.")
                return
            await self._revise(
                query.edit_message_text, query.message.chat_id, week,
                ApprovalDecision(approved=False, decided_at=self._today(), grocery_edits=edits),
                "Updating the list...",
            )
            return

    async def _resume(self, query, action: str, key: str) -> None:
        """Resume the suspended graph with the human's decision."""
        approved = action == kb.ACTION_APPROVE
        try:
            week = date.fromisoformat(key)
        except ValueError:
            # A "Drop <recipe>" button from before swaps kept the week.
            await query.edit_message_text("That button is out of date - tap Swap a meal again.")
            return

        decision = ApprovalDecision(
            approved=approved,
            decided_at=date.today(),
            decided_by=str(query.from_user.id) if query.from_user else None,
        )

        await query.edit_message_text(
            "Approved. Building the order next."
            if approved
            else "Replanning without that meal..."
        )
        # Approval writes the pantry to Notion; keep the bot responsive.
        state = await asyncio.to_thread(self._orchestrator.resume, week, decision)

        if state.get("status") == "awaiting_approval" or "grocery_list" in state:
            await self._send_approval(query.message.chat_id, None, state, week)

    # -- outbound --------------------------------------------------------

    async def send_approval(self, chat_id: int, ctx, state, week: date) -> None:
        """For the scheduled weekly job, which is outside any chat's update."""
        await self._send_approval(chat_id, ctx, state, week)

    async def _send_approval(self, chat_id: int, ctx, state, week: date) -> None:
        plan = state.get("plan")
        grocery = state.get("grocery_list")
        if plan is None:
            return
        lookup = recipe_lookup(state)

        text = render.render_plan(plan, lookup)
        attention = render.render_attention(state.get("concerns", []), grocery)
        if attention:
            text = attention + "\n\n" + text
        changes = render.render_changes(
            state.get("swap_note", ""), state.get("grocery_edits", []), grocery
        )
        if changes:
            text = changes + "\n\n" + text
        if grocery:
            text += "\n\n" + render.render_item_count(len(grocery.all_lines), len(grocery.orders))

        bot = ctx.bot if ctx else None
        if bot is None:
            from telegram import Bot

            bot = Bot(self._token)

        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb.approval_keyboard(week, can_swap=bool(plan.cook_sessions)),
        )


def _prepare_pdf_bytes(data: bytes, name: str, llm, caption: str | None):
    """`prepare_pdf` reads from a path, so the upload goes to a temporary file
    that is gone again before this returns."""
    import tempfile
    from pathlib import Path

    from ...ingestion.llm_import import prepare_pdf

    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / (Path(name).name or "recipe.pdf")
        pdf.write_bytes(data)
        return prepare_pdf(pdf, llm, title_hint=caption)


class TelegramApprover:
    """ApprovalPort implementation.

    Deliberately synchronous and side-effect-light: the graph calls this, then
    interrupts. Actual delivery happens on the bot's event loop.
    """

    def __init__(self, bot: MonicaBot | None = None, notifier=None) -> None:
        self._bot = bot
        self._notifier = notifier
        self.pending: list[tuple[MealPlan, GroceryList]] = []

    def request_approval(self, plan: MealPlan, grocery: GroceryList) -> str:
        self.pending.append((plan, grocery))
        return f"approval-{plan.week_start.isoformat()}"

    def notify(self, text: str) -> None:
        log.info("notify: %s", text)
        if self._notifier is not None:
            self._notifier.send(text)
