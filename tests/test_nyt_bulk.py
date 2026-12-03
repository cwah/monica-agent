"""Import all: every missing On Rotation recipe, one confirmation, no review."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx

from monica.ingestion import nyt as nyt_module
from monica.ingestion.nyt import NytCookingClient
from monica.ingestion.nyt_sync import bulk_summary, import_missing, messages, sync_notes
from monica.integrations.telegram.bot import MonicaBot
from tests.test_nyt_import import RECIPE
from tests.test_nyt_sync import FOLDER, _item, _library

CHAT = 42


def _recipe(rid, title, **over):
    return {**RECIPE, "id": int(rid), "name": title,
            "url": f"https://cooking.nytimes.com/recipes/{rid}-{title.lower().replace(' ', '-')}",
            **over}


def _nyt(recipes, *, broken=(), empty=(), reject_from=None, overrides=None):
    """Folder + recipe + notes endpoints. `recipes` is {id: title}; `overrides`
    replaces fields of one recipe's response, {id: {field: value}}."""
    calls = []

    def handler(request):
        path = request.url.path
        if "recipe_box_search" in path:
            items = [_item(r, t) for r, t in recipes.items()]
            return httpx.Response(200, json={"name": "On Rotation", "collectables": items,
                                             "collectables_count": len(items)})
        if path.endswith("/private_notes"):
            return httpx.Response(200, json=[])
        rid = path.rstrip("/").split("/")[-1]
        calls.append(rid)
        if reject_from is not None and len(calls) > reject_from:
            return httpx.Response(401)
        if rid in broken:
            return httpx.Response(500)
        if rid in empty:
            return httpx.Response(200, json=_recipe(rid, recipes[rid], parts=[]))
        return httpx.Response(200, json=_recipe(rid, recipes[rid], **(overrides or {}).get(rid, {})))

    inner = httpx.Client(base_url="https://cooking.nytimes.com", transport=httpx.MockTransport(handler))
    client = NytCookingClient("c", client=inner)
    client.calls = calls
    return client


def _titles(repo):
    return sorted(r.title for r in repo.list_recipes())


def test_every_missing_recipe_is_imported_and_present_ones_are_left_alone():
    repo = _library(n1=[])                       # recipe 1 is already in Monica
    nyt = _nyt({"1": "Already Here", "7": "Zucchini Fish", "8": "Apple Fish"})
    report = import_missing(repo, nyt, FOLDER, pause=0)

    assert sorted(r.title for r in report.imported) == ["Apple Fish", "Zucchini Fish"]
    assert "Apple Fish" in _titles(repo) and "Zucchini Fish" in _titles(repo)
    assert "1" not in nyt.calls                  # never re-fetched, never re-imported


def test_a_rerun_imports_nothing():
    repo = _library(plain=[])
    import_missing(repo, _nyt({"7": "Fish Bake"}), FOLDER, pause=0)
    report = import_missing(repo, _nyt({"7": "Fish Bake"}), FOLDER, pause=0)
    assert report.imported == []
    assert "Nothing to import" in bulk_summary(report)


def test_unreadable_and_empty_recipes_are_skipped_not_saved_and_the_rest_continue():
    repo = _library(plain=[])
    nyt = _nyt({"7": "Broken Fish", "8": "Empty Fish", "9": "Good Fish"}, broken={"7"}, empty={"8"})
    report = import_missing(repo, nyt, FOLDER, pause=0)

    assert [r.title for r in report.imported] == ["Good Fish"]
    assert {t for t, _ in report.skipped} == {"Broken Fish", "Empty Fish"}
    assert "Empty Fish" not in _titles(repo)
    text = bulk_summary(report)
    assert "Broken Fish" in text and "Empty Fish" in text and "offers them again" in text


def test_an_expired_cookie_stops_the_import_and_keeps_what_landed():
    repo = _library(plain=[])
    nyt = _nyt({"7": "A Fish", "8": "B Fish", "9": "C Fish"}, reject_from=1)
    report = import_missing(repo, nyt, FOLDER, pause=0)
    assert [r.title for r in report.imported] == ["A Fish"]
    assert report.auth_error
    assert "cookie" in bulk_summary(report).lower()


def test_one_failed_save_does_not_lose_the_others():
    repo = _library(plain=[])
    real_upsert = repo.upsert_recipe

    def flaky(recipe):
        if recipe.title == "B Fish":
            raise RuntimeError("notion timeout")
        return real_upsert(recipe)

    repo.upsert_recipe = flaky
    report = import_missing(repo, _nyt({"7": "A Fish", "8": "B Fish", "9": "C Fish"}), FOLDER, pause=0)
    assert [r.title for r in report.imported] == ["A Fish", "C Fish"]
    assert report.skipped[0][0] == "B Fish" and "notion timeout" in report.skipped[0][1]


def test_an_unreadable_folder_attempts_nothing():
    def handler(request):
        return httpx.Response(500)

    inner = httpx.Client(base_url="https://cooking.nytimes.com", transport=httpx.MockTransport(handler))
    report = import_missing(_library(plain=[]), NytCookingClient("c", client=inner), FOLDER, pause=0)
    assert report.imported == [] and report.folder_error
    assert bulk_summary(report).startswith("Nothing imported")


def test_the_summary_points_at_what_needs_a_look_in_notion():
    lettuce = {"parts": [{"name": "", "ingredients": [
        {"display_quantity": "1", "display_text": "head lettuce"}]}]}
    nyt = _nyt({"7": "Side Salad"}, overrides={"7": lettuce})
    text = bulk_summary(import_missing(_library(plain=[]), nyt, FOLDER, pause=0))
    assert "No protein recognised" in text and "Side Salad" in text


def test_import_all_is_offered_on_the_first_list_message_only():
    items = {str(i): f"Fish {i}" for i in range(100, 140)}
    report = sync_notes(_library(plain=[]), _nyt(items), collection_id=FOLDER)
    lists = messages(report)[1:]
    assert [m.import_all for m in lists] == [40, 0]


# --- the bot --------------------------------------------------------------


def _bot(monkeypatch, nyt, repo):
    monkeypatch.setattr(nyt_module, "NytCookingClient", lambda cookie: nyt)
    return MonicaBot(token="t", allowed_chat_ids=[CHAT], orchestrator=None, recipes=repo,
                     nyt_cookie="c", nyt_collection_id=FOLDER)


def _tap(bot, data):
    sent, edited, kwargs = [], [], []

    async def reply_text(text, **kw):
        sent.append(text)
        kwargs.append(kw)

    async def edit_message_text(text, **kw):
        edited.append(text)

    async def answer(*a, **k):
        return None

    message = SimpleNamespace(reply_text=reply_text, chat_id=CHAT)
    query = SimpleNamespace(data=data, message=message, answer=answer,
                            edit_message_text=edit_message_text)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT), callback_query=query)
    asyncio.run(bot.on_callback(update, None))
    return sent, edited, kwargs


def test_the_first_list_message_leads_with_import_all(monkeypatch):
    bot = _bot(monkeypatch, _nyt({"7": "A Fish", "8": "B Fish"}), _library(plain=[]))
    sent, kwargs = [], []

    async def reply_text(text, **kw):
        sent.append(text)
        kwargs.append(kw)

    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT),
                             message=SimpleNamespace(reply_text=reply_text))
    asyncio.run(bot.cmd_nyt(update, None))
    first = kwargs[-1]["reply_markup"].inline_keyboard[0][0]
    assert (first.text, first.callback_data) == ("Import all 2", "nyt*|ask")


def test_import_all_asks_once_then_imports(monkeypatch):
    repo = _library(plain=[])
    bot = _bot(monkeypatch, _nyt({"7": "A Fish", "8": "B Fish"}), repo)

    sent, _, kwargs = _tap(bot, "nyt*|ask")
    assert "without reviewing each" in sent[-1]
    assert [b.text for b in kwargs[-1]["reply_markup"].inline_keyboard[0]] == ["Yes, import all", "Cancel"]
    assert "A Fish" not in _titles(repo)          # asking writes nothing

    sent, edited, _ = _tap(bot, "nyt*|go")
    assert "A Fish" in _titles(repo) and "B Fish" in _titles(repo)
    assert "Importing every missing recipe" in edited[-1]   # the confirm turns into progress
    assert "Imported 2" in sent[-1]
    assert bot._nyt_running is False


def test_cancel_imports_nothing(monkeypatch):
    repo = _library(plain=[])
    bot = _bot(monkeypatch, _nyt({"7": "A Fish"}), repo)
    _, edited, _ = _tap(bot, "nyt*|no")
    assert "Cancelled" in edited[-1]
    assert "A Fish" not in _titles(repo)


def test_import_all_will_not_run_alongside_another_sync(monkeypatch):
    repo = _library(plain=[])
    bot = _bot(monkeypatch, _nyt({"7": "A Fish"}), repo)
    bot._nyt_running = True
    _, edited, _ = _tap(bot, "nyt*|go")
    assert "already running" in edited[-1]
    assert "A Fish" not in _titles(repo)
