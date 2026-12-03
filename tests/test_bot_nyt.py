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
        def list_recipes(self, *, only_active=True):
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



def _capturing_update():
    """A fake update that records each reply's text and keyword arguments."""
    sent, kwargs = [], []

    async def reply_text(text, **kw):
        sent.append(text)
        kwargs.append(kw)

    message = SimpleNamespace(reply_text=reply_text, text="", chat_id=CHAT)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT), message=message)
    return update, sent, kwargs


def test_nyt_command_offers_an_import_button_per_missing_recipe(monkeypatch):
    from tests.test_nyt_sync import FOLDER, _item, _nyt_server

    server = _nyt_server([_item(1), _item(7, "Zucchini Bake")])
    monkeypatch.setattr(nyt_module, "NytCookingClient", lambda cookie: server)
    update, sent, kwargs = _capturing_update()
    bot = MonicaBot(token="t", allowed_chat_ids=[CHAT], orchestrator=None,
                    recipes=_library(n1=[]), nyt_cookie="c", nyt_collection_id=FOLDER)
    asyncio.run(bot.cmd_nyt(update, None))

    assert "1 of 2 recipes are not in Monica" in sent[-1]
    buttons = [b for row in kwargs[-1]["reply_markup"].inline_keyboard for b in row]
    assert [(b.text, b.callback_data) for b in buttons] == [("Zucchini Bake", "nyt+|7")]
    assert kwargs[-1]["link_preview_options"].is_disabled


def _bot_with_api(monkeypatch, **kw):
    from tests.test_nyt_import import _client

    client = _client(**kw)
    monkeypatch.setattr(nyt_module, "NytCookingClient", lambda cookie: client)
    return MonicaBot(token="t", allowed_chat_ids=[CHAT], orchestrator=None,
                     recipes=_library(plain=[]), nyt_cookie="c")


def test_tapping_import_stages_the_recipe_for_save(monkeypatch):
    bot = _bot_with_api(monkeypatch)
    update, sent, kwargs = _capturing_update()
    query = SimpleNamespace(data="nyt+|768942440", message=update.message, answer=_noop)
    update.callback_query = query
    asyncio.run(bot.on_callback(update, None))

    assert "Pesto White Fish" in sent[-1]
    save = kwargs[-1]["reply_markup"].inline_keyboard[0][0]
    assert save.text == "Save"
    assert bot._staging            # staged, not written
    assert not any("Pesto" in r.title for r in bot._recipes.list_recipes())


def test_a_pasted_nyt_link_uses_the_api_not_the_page(monkeypatch):
    from monica.ingestion import web

    def no_scraping(*a, **k):
        raise AssertionError("an NYT page was fetched")

    monkeypatch.setattr(web, "ingest_url", no_scraping)
    bot = _bot_with_api(monkeypatch)
    update, sent, _ = _capturing_update()
    update.message.text = "https://cooking.nytimes.com/recipes/768942440-pesto-white-fish"
    asyncio.run(bot.on_url(update, None))
    assert "Pesto White Fish" in sent[-1]


def test_an_import_with_an_expired_cookie_says_so(monkeypatch):
    bot = _bot_with_api(monkeypatch, status=401)
    update, sent, _ = _capturing_update()
    update.callback_query = SimpleNamespace(data="nyt+|1", message=update.message, answer=_noop)
    asyncio.run(bot.on_callback(update, None))
    assert "cookie" in sent[-1].lower()
    assert not bot._staging


async def _noop(*a, **k):
    return None
