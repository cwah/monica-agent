"""Run Monica unattended: the Telegram bot plus its weekly and daily jobs.

    .venv/bin/python scripts/run_monica.py

A long-running process for an always-on machine; `deploy/monica.service` runs
it under systemd. It:

- plans next week every `MONICA_PLAN_DAY` at `MONICA_PLAN_TIME` and sends the
  plan to Telegram for approval, after a health check;
- checks health every day at `MONICA_CHECK_TIME`, alerting once per problem,
  and reminds the day before the first order if a plan is still unapproved;
- on cook nights at `MONICA_COOK_CHECK_TIME`, asks whether dinner happened,
  logs it, and takes the reply as a note on that recipe;
- answers the bot's buttons and commands in between.

Refuses to start on stand-in data: if Notion, the calendar or Telegram is not
really there, it says so and exits rather than planning a plausible week from
the seed. On startup inside the planning window (plan day through Saturday) it
plans at once, so a reboot does not cost a week.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from monica.config import settings
from monica.health import run_checks
from monica.integrations.calendar.google import CalendarAuthError
from monica.integrations.telegram.bot import MonicaBot, TelegramApprover
from monica.integrations.telegram.notify import TelegramNotifier
from monica.runner import Runner, in_planning_window, next_sunday, scheduler_day
from monica.wire import NotLive, build

log = logging.getLogger("monica")

#: Exit status meaning "a human has to fix configuration". The systemd unit does
#: not restart on it: a restart loop would re-send the same alert every minute.
NEEDS_HUMAN = 2


def clock_time(value: str, tz: ZoneInfo) -> time:
    hour, minute = (int(part) for part in value.split(":"))
    return time(hour, minute, tzinfo=tz)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # httpx logs every request URL at INFO, and Telegram's URLs contain the bot
    # token - which would put it in the journal every few seconds.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not settings.has_telegram:
        print(
            "Telegram is not configured, so approvals and alerts would go nowhere.\n"
            "Set MONICA_TELEGRAM_BOT_TOKEN and MONICA_TELEGRAM_ALLOWED_CHAT_IDS - "
            "see 'Running unattended' in scripts/README.md.",
            file=sys.stderr,
        )
        return NEEDS_HUMAN

    tz = ZoneInfo(settings.timezone)
    notifier = TelegramNotifier(settings.telegram_bot_token, settings.telegram_allowed_chat_ids)
    approver = TelegramApprover(notifier=notifier)

    try:
        orch, report = build(approver=approver, interactive=False, require_live=True)
    except (NotLive, CalendarAuthError) as exc:
        log.error("not starting: %s", exc)
        notifier.send(f"Monica did not start: {exc}\nRun scripts/check_health.py on the server for the fix.")
        return NEEDS_HUMAN
    log.info("wired: %s", report)

    runner = Runner(
        orchestrator=orch,
        notify=notifier.send,
        health=run_checks,
        clock=lambda: datetime.now(tz).date(),
    )
    # Reads photos, PDFs and pages without recipe markup. Optional: without it
    # those imports say what is missing, and links with markup still work.
    llm = None
    if settings.anthropic_api_key:
        from monica.integrations.llm import AnthropicLLM

        llm = AnthropicLLM()

    bot = MonicaBot(
        token=settings.telegram_bot_token,
        allowed_chat_ids=settings.telegram_allowed_chat_ids,
        orchestrator=orch,
        recipes=orch.recipes,
        nyt_cookie=settings.nyt_cookie or None,
        nyt_collection_id=settings.nyt_collection_id,
        runner=runner,
        plans=orch.plans,
        llm=llm,
    )
    approver._bot = bot

    async def weekly(ctx) -> None:
        # The graph is synchronous and slow (Notion); keep the bot responsive.
        outcome = await asyncio.to_thread(runner.weekly)
        log.info("weekly: %s %s %s", outcome.kind, outcome.week, outcome.detail)
        if outcome.kind == "planned":
            for chat in settings.telegram_allowed_chat_ids:
                await bot.send_approval(chat, ctx, outcome.state, outcome.week)

    async def daily(ctx) -> None:
        await asyncio.to_thread(runner.daily)

    async def cook_check(ctx) -> None:
        await bot.send_cook_checks(ctx.bot)

    async def dish_photo(ctx) -> None:
        await bot.send_dish_photo_reminders(ctx.bot)

    app = bot.build()
    jobs = app.job_queue
    jobs.run_daily(
        weekly,
        time=clock_time(settings.plan_time, tz),
        days=(scheduler_day(settings.plan_day),),
        name="weekly-plan",
    )
    jobs.run_daily(daily, time=clock_time(settings.check_time, tz), name="daily-check")
    if settings.cook_check_time.strip():
        jobs.run_daily(
            cook_check, time=clock_time(settings.cook_check_time, tz), name="cook-check"
        )
    if settings.dish_photo_time.strip():
        jobs.run_daily(
            dish_photo, time=clock_time(settings.dish_photo_time, tz), name="dish-photo"
        )

    today = datetime.now(tz).date()
    started = (
        f"Monica is running. Plans go out {settings.plan_day.title()}s at "
        f"{settings.plan_time} ({settings.timezone})."
    )
    upcoming = next_sunday(today)
    if in_planning_window(today, settings.plan_day):
        status = runner.week_status(upcoming)
        if status == "none":
            jobs.run_once(weekly, when=5, name="catch-up-plan")
            started += f" Planning the week of {upcoming:%b %-d} now - today is past the plan day."
        else:
            started += f" The week of {upcoming:%b %-d} is already {status}."
    notifier.send(started)

    app.run_polling()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
