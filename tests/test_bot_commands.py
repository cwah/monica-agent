"""/help, and Telegram's "/" menu, both built from the one command list."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

from telegram.ext import CommandHandler

from monica.integrations.telegram.bot import COMMANDS, MonicaBot, help_text

CHAT = 42


def _bot():
    return MonicaBot(token="123:abc", allowed_chat_ids=[CHAT], orchestrator=None, recipes=None)


def _update(chat=CHAT):
    sent = []

    async def reply_text(text, **_):
        sent.append(text)

    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat),
                           message=SimpleNamespace(reply_text=reply_text)), sent


def test_every_command_has_a_handler_and_a_help_line():
    app = _bot().build()
    handled = {c for h in app.handlers[0] if isinstance(h, CommandHandler) for c in h.commands}
    assert handled == {name for name, _, _ in COMMANDS}
    for name, _, _ in COMMANDS:
        assert f"/{name} - " in help_text()


def test_menu_entries_are_valid_for_telegram():
    # Telegram rejects the whole set if any one entry breaks these rules.
    for name, _, description in COMMANDS:
        assert re.fullmatch(r"[a-z0-9_]{1,32}", name)
        assert 3 <= len(description) <= 256


def test_help_and_start_list_the_commands():
    for method in ("cmd_help", "cmd_start"):
        update, sent = _update()
        asyncio.run(getattr(_bot(), method)(update, None))
        assert "/note - " in sent[-1] and "/status - " in sent[-1]


def test_strangers_get_no_help():
    update, sent = _update(chat=999)
    asyncio.run(_bot().cmd_help(update, None))
    assert sent == []


def test_the_menu_is_set_only_for_allowed_chats_and_a_failure_is_not_fatal():
    calls = []

    async def set_my_commands(commands, scope):
        calls.append((scope.chat_id, [c.command for c in commands]))
        raise RuntimeError("telegram down")

    app = SimpleNamespace(bot=SimpleNamespace(set_my_commands=set_my_commands))
    asyncio.run(_bot().register_commands(app))  # must not raise
    assert calls == [(CHAT, [name for name, _, _ in COMMANDS])]
