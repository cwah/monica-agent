"""Telegram bot: the only human interface.

Three responsibilities:

1. **Ingestion** - a pasted URL or an uploaded photo becomes a staged recipe the
   user confirms before it is written to Notion.
2. **Planning** - /plan goes through the runner, exactly like the weekly job:
   a week already waiting is shown again, an approved one is left alone, and
   only a week with no plan is planned, after a health check.
3. **Resuming** - a button tap resumes the suspended run with a decision.

Authorisation is a hard allowlist on chat id. This bot can eventually place
grocery orders, so an unknown chat gets nothing, not even an error that confirms
the bot exists.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta
from typing import Any

from telegram import LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ...graph.state import ApprovalDecision
from ...models import GroceryList, MealPlan
from . import keyboards as kb
from . import render

log = logging.getLogger(__name__)

URL_PATTERN = r"https?://\S+"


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
        #: One NYT sync at a time; a second tap while one runs would race it.
        self._nyt_running = False
        #: Recipes parsed but not yet confirmed, keyed by a short token.
        self._staging: dict[str, Any] = {}
        #: Chat to notify when the graph reaches the approval node.
        self._approval_chat: int | None = None

    # -- wiring ----------------------------------------------------------

    def build(self) -> Application:
        app = Application.builder().token(self._token).build()
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("plan", self.cmd_plan))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("nyt", self.cmd_nyt))
        app.add_handler(MessageHandler(filters.Regex(URL_PATTERN), self.on_url))
        app.add_handler(MessageHandler(filters.PHOTO, self.on_photo))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_error_handler(self.on_error)
        return app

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
        await update.message.reply_text(
            "Send a recipe link or a photo to add it. /plan builds next week. "
            "/nyt pulls your NYT Cooking notes in and lists On Rotation recipes not yet imported."
        )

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

        token = result.recipe.id[:40]
        self._staging[token] = result
        await reply(
            render.render_ingestion(result),
            parse_mode=ParseMode.HTML,
            reply_markup=kb.ingestion_keyboard(token),
        )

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
            result = ingest_url(match.group(), llm=self._llm)
        except Exception as exc:  # noqa: BLE001 - report, never crash the bot
            await update.message.reply_text(f"Could not parse that page: {exc}")
            return

        token = result.recipe.id[:40]
        self._staging[token] = result
        await update.message.reply_text(
            render.render_ingestion(result),
            parse_mode=ParseMode.HTML,
            reply_markup=kb.ingestion_keyboard(token),
        )

    async def on_photo(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        if self._llm is None:
            await update.message.reply_text("Image ingestion needs an LLM configured.")
            return

        from ...ingestion.vision import ingest_image

        photo = update.message.photo[-1]  # highest resolution
        file = await ctx.bot.get_file(photo.file_id)
        image_bytes = bytes(await file.download_as_bytearray())

        await update.message.reply_text("Reading that photo...")
        try:
            result = ingest_image(
                image_bytes, llm=self._llm, title_hint=update.message.caption or None
            )
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(f"Could not read that image: {exc}")
            return

        token = result.recipe.id[:40]
        self._staging[token] = result
        await update.message.reply_text(
            render.render_ingestion(result),
            parse_mode=ParseMode.HTML,
            reply_markup=kb.ingestion_keyboard(token),
        )

    # -- callbacks -------------------------------------------------------

    async def on_callback(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            return
        query = update.callback_query
        await query.answer()
        action, key = kb.decode(query.data or "")

        if action == kb.ACTION_CONFIRM_INGEST:
            result = self._staging.pop(key, None)
            if result is None:
                await query.edit_message_text("That recipe is no longer staged.")
                return
            saved = self._recipes.upsert_recipe(result.recipe)
            await query.edit_message_text(render.render_saved(saved.title), parse_mode=ParseMode.HTML)
            return

        if action == kb.ACTION_IMPORT_NYT:
            # A new message, so the list keeps its buttons for the next import.
            await query.message.reply_text("Reading that recipe from your NYT account...")
            await self._stage_nyt(query.message.reply_text, key)
            return

        if action == kb.ACTION_IMPORT_ALL_NYT:
            await self._import_all_nyt(query, key)
            return

        if action == kb.ACTION_DISCARD_INGEST:
            self._staging.pop(key, None)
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
            lookup = {r.id: r for r in values.get("candidate_recipes", [])}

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
            ids = plan.recipe_ids if plan else []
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
        lookup = {r.id: r for r in state.get("candidate_recipes", [])}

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
