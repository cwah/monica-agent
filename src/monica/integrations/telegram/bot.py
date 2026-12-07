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

Authorisation is a hard allowlist on chat id. This bot can eventually place
grocery orders, so an unknown chat gets nothing, not even an error that confirms
the bot exists.
"""

from __future__ import annotations

import asyncio
import logging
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

from ... import cooked
from ...graph.state import ApprovalDecision, recipe_lookup
from ...models import GroceryList, MealPlan
from . import keyboards as kb
from . import render

log = logging.getLogger(__name__)

URL_PATTERN = r"https?://\S+"

#: How long after "Made it" the next message still counts as that recipe's
#: note. Past it, a message typed the next day would land on last night's dish.
NOTE_WINDOW_SECONDS = 12 * 3600

#: Telegram will not hand a bot a file larger than this.
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

NO_LLM = (
    "Reading {what} needs the Anthropic API: MONICA_ANTHROPIC_API_KEY is not set on the server."
)

NOTE_USAGE = "To add a note: /note <part of the recipe's title>: <your note>"

#: Every command: (name, method, menu description). The one list behind the
#: handlers, /help and Telegram's "/" menu, so a new command cannot be missing
#: from any of them.
COMMANDS = (
    ("plan", "cmd_plan", "Plan next week, or show the plan waiting for approval"),
    ("note", "cmd_note", "Add a note to a recipe: /note <title words>: <note>"),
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
        "On cook nights Monica asks after dinner whether you made it, and takes a note.",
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
        #: Chat to notify when the graph reaches the approval node.
        self._approval_chat: int | None = None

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
        """A plain message: a note, if one was just asked for."""
        if not self._authorized(update):
            return
        chat = update.effective_chat.id
        waiting = self._awaiting_note.pop(chat, None)
        if waiting is None or time.monotonic() - waiting[2] > NOTE_WINDOW_SECONDS:
            await update.message.reply_text(NOTE_USAGE)
            return
        recipe_id, title, _ = waiting
        await self._save_note(update.message.reply_text, recipe_id, title, update.message.text or "")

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
        if not self._authorized(update):
            return
        if self._llm is None:
            await update.message.reply_text(NO_LLM.format(what="a photo"))
            return

        from ...ingestion.vision import ingest_image

        photo = update.message.photo[-1]  # highest resolution
        file = await ctx.bot.get_file(photo.file_id)
        image_bytes = bytes(await file.download_as_bytearray())

        await update.message.reply_text("Reading that photo...")
        try:
            result = await asyncio.to_thread(
                ingest_image, image_bytes, llm=self._llm, title_hint=update.message.caption or None
            )
        except Exception as exc:  # report, never crash the bot
            log.exception("reading a photo failed")
            await update.message.reply_text(f"Could not read that image: {exc}")
            return
        await self._stage(update.message.reply_text, result)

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

    async def _stage(self, reply, result, *, cover=None) -> None:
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
        text = render.render_ingestion(result)
        if similar:
            text = render.render_similar(similar) + "\n\n" + text
        await reply(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb.ingestion_keyboard(token, similar=bool(similar)),
        )

    async def _replace_staged(self, query, key: str) -> None:
        """Refresh a saved recipe from the staged copy, keeping the household's edits.

        The cover is left alone: the recipe already has one, and it may be a
        photo of the household's own cooking.
        """
        result = self._staging.pop(key, None)
        self._covers.pop(key, None)
        self._replacing.discard(key)
        if result is None:
            await query.edit_message_text("That recipe is no longer staged.")
            return
        await query.edit_message_text(f"Updating {result.recipe.title}...")
        try:
            updated = await asyncio.to_thread(self._recipes.refresh_from_source, result.recipe)
        except Exception as exc:  # report, never crash the bot
            log.exception("replacing %s failed", result.recipe.id)
            self._staging[key] = result
            self._replacing.add(key)
            await query.edit_message_text(
                f"Could not update {result.recipe.title}: {exc}",
                reply_markup=kb.replace_keyboard(key),
            )
            return
        if updated is None:
            await query.edit_message_text(
                f"{result.recipe.title} is no longer in the library. Send it again to save it as new."
            )
            return
        await query.edit_message_text(render.render_replaced(updated.title), parse_mode=ParseMode.HTML)

    async def _save_staged(self, query, key: str) -> None:
        if key in self._replacing:
            # A stale Save button from before the recipe was saved: never upsert over it.
            await self._replace_staged(query, key)
            return
        result = self._staging.pop(key, None)
        cover = self._covers.pop(key, None)
        if result is None:
            await query.edit_message_text("That recipe is no longer staged.")
            return
        await query.edit_message_text(f"Saving {result.recipe.title}...")
        try:
            saved = await asyncio.to_thread(self._recipes.upsert_recipe, result.recipe)
        except Exception as exc:  # report, never crash the bot
            log.exception("saving %s failed", result.recipe.id)
            # Staged again, so Save can simply be tapped once more.
            self._staging[key] = result
            if cover:
                self._covers[key] = cover
            await query.edit_message_text(
                f"Could not save {result.recipe.title}: {exc}",
                reply_markup=kb.ingestion_keyboard(key),
            )
            return

        text = render.render_saved(saved.title)
        set_cover = getattr(self._recipes, "set_cover_from_bytes", None)
        if (
            cover and saved.notion_page_id and set_cover
            and not await asyncio.to_thread(set_cover, saved.notion_page_id, *cover)
        ):
            text += " " + render._i("(the photo could not be set as its cover)")
        await query.edit_message_text(text, parse_mode=ParseMode.HTML)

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
            self._staging.pop(key, None)
            self._covers.pop(key, None)
            self._replacing.discard(key)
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
                text, parse_mode=ParseMode.HTML, reply_markup=kb.approval_keyboard(week)
            )
            return

        if action == kb.ACTION_SWAP:
            week = date.fromisoformat(key)
            snapshot = self._orchestrator.state(week)
            plan = (getattr(snapshot, "values", {}) or {}).get("plan")
            # Sides too: dropping one replans with another side, or none.
            ids = plan.dish_ids if plan else []
            await query.edit_message_reply_markup(reply_markup=kb.swap_keyboard(week, ids))

    async def _resume(self, query, action: str, key: str) -> None:
        """Resume the suspended graph with the human's decision."""
        approved = action == kb.ACTION_APPROVE
        # On reject, `key` may be a recipe id rather than a week.
        try:
            week = date.fromisoformat(key)
            rejected: list[str] = []
        except ValueError:
            week = next_sunday()
            rejected = [key]

        decision = ApprovalDecision(
            approved=approved,
            decided_at=date.today(),
            decided_by=str(query.from_user.id) if query.from_user else None,
            rejected_recipe_ids=rejected,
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
            reply_markup=kb.approval_keyboard(week),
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
