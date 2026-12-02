"""The bot's /nyt command, driven with a fake Telegram update."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from monica.ingestion import nyt as nyt_module
from monica.integrations.telegram.bot import MonicaBot
from tests.test_nyt_sync import _library, _notes, _notes_server

CHAT = 42


def _update():
    sent: list[str] = []

    async def reply_text(text, **_):
        sent.append(text)

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=CHAT),
        message=SimpleNamespace(reply_text=reply_text),
    )
    return update, sent


def _bot(repo, cookie="cookie"):
    return MonicaBot(token="t", allowed_chat_ids=[CHAT], orchestrator=None,
                     recipes=repo, nyt_cookie=cookie)


def test_nyt_command_syncs_and_reports(monkeypatch):
    repo = _library(n1=[])
    server = _notes_server({"1": ["Add lime"]})
    monkeypatch.setattr(nyt_module, "NytCookingClient", lambda cookie: server)

    update, sent = _update()
    asyncio.run(_bot(repo).cmd_nyt(update, None))

    assert _notes(repo, "r0") == ["Add lime"]
    assert "1 added" in sent[-1] and "Add lime" in sent[-1]


def test_nyt_command_without_a_cookie_says_so():
    update, sent = _update()
    asyncio.run(_bot(_library(n1=[]), cookie=None).cmd_nyt(update, None))
    assert "MONICA_NYT_COOKIE" in sent[-1]


def test_an_expired_cookie_reaches_the_chat(monkeypatch):
    server = _notes_server({}, reject={"1"})
    monkeypatch.setattr(nyt_module, "NytCookingClient", lambda cookie: server)
    update, sent = _update()
    asyncio.run(_bot(_library(n1=[])).cmd_nyt(update, None))
    assert "cookie" in sent[-1].lower()


def test_an_unexpected_error_reaches_the_chat_and_frees_the_command(monkeypatch):
    class BrokenLibrary:
        def list_recipes(self):
            raise RuntimeError("notion down")

    monkeypatch.setattr(nyt_module, "NytCookingClient", lambda cookie: _notes_server({}))
    bot = _bot(BrokenLibrary())
    update, sent = _update()
    asyncio.run(bot.cmd_nyt(update, None))
    assert "notion down" in sent[-1]
    assert bot._nyt_running is False


def test_strangers_get_nothing():
    update, sent = _update()
    update.effective_chat.id = 999
    asyncio.run(_bot(_library(n1=[])).cmd_nyt(update, None))
    assert sent == []

