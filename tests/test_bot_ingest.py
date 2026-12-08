"""Recipe import from Telegram: PDFs, links and photos, staged until Save."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from monica.health import Status, check_anthropic
from monica.ingestion import web
from monica.ingestion.web import IngestionResult
from monica.integrations.memory import InMemoryRecipeRepository
from monica.integrations.telegram.bot import MonicaBot
from monica.seed import loader
from tests.test_pdf_ingestion import FIXTURE, FakeLLM

CHAT = 42


class CoveringRepo(InMemoryRecipeRepository):
    """The in-memory library plus Notion's cover upload, recorded."""

    def __init__(self, recipes=None, *, cover_ok=True):
        super().__init__(recipes if recipes is not None else [])
        self.covers: list[tuple[str, int, str]] = []
        self.originals: list[tuple[str, bytes, str]] = []
        self._cover_ok = cover_ok

    def upsert_recipe(self, recipe):
        saved = super().upsert_recipe(recipe)
        return saved.model_copy(update={"notion_page_id": f"page-{recipe.id}"})

    def refresh_from_source(self, recipe):
        updated = super().refresh_from_source(recipe)
        return updated and updated.model_copy(update={"notion_page_id": f"page-{recipe.id}"})

    def set_cover_from_bytes(self, page_id, data, filename, media_type):
        self.covers.append((page_id, len(data), media_type))
        return self._cover_ok

    def attach_original(self, page_id, data, filename, media_type):
        self.originals.append((page_id, bytes(data), media_type))
        return self._cover_ok


def _bot(repo=None, llm=None):
    return MonicaBot(token="t", allowed_chat_ids=[CHAT], orchestrator=None,
                     recipes=repo if repo is not None else CoveringRepo(), llm=llm)


def _update(*, text="", document=None, photo=None, caption=None, file_bytes=b""):
    sent, kwargs = [], []

    async def reply_text(text, **kw):
        sent.append(text)
        kwargs.append(kw)

    async def download_as_bytearray():
        return bytearray(file_bytes)

    async def get_file(file_id):
        return SimpleNamespace(download_as_bytearray=download_as_bytearray)

    message = SimpleNamespace(text=text, document=document, photo=photo, caption=caption,
                              chat_id=CHAT, reply_text=reply_text)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT), message=message)
    ctx = SimpleNamespace(bot=SimpleNamespace(get_file=get_file))
    return update, ctx, sent, kwargs


def _pdf_doc(name="braised-chicken.pdf", size=None, mime="application/pdf"):
    return SimpleNamespace(file_id="f1", file_name=name, mime_type=mime,
                           file_size=size if size is not None else FIXTURE.stat().st_size)


def _tap(bot, data):
    edits, markups = [], []

    async def edit_message_text(text, **kw):
        edits.append(text)
        markups.append(kw.get("reply_markup"))

    async def answer(*a, **k):
        return None

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=CHAT),
        callback_query=SimpleNamespace(data=data, answer=answer, edit_message_text=edit_message_text,
                                       message=SimpleNamespace(chat_id=CHAT)),
    )
    asyncio.run(bot.on_callback(update, None))
    return edits, markups


def _save_button(kwargs):
    return kwargs[-1]["reply_markup"].inline_keyboard[0][0].callback_data


# -- PDFs --------------------------------------------------------------------


def test_a_pdf_is_parsed_staged_and_saved_with_its_photo(monkeypatch):
    from monica.ingestion import llm_import

    cover = (b"x" * 9000, "photo.jpg", "image/jpeg")
    monkeypatch.setattr(llm_import, "extract_cover_image", lambda pdf: cover)
    repo = CoveringRepo()
    llm = FakeLLM()
    bot = _bot(repo, llm)

    update, ctx, sent, kwargs = _update(document=_pdf_doc(), file_bytes=FIXTURE.read_bytes())
    asyncio.run(bot.on_document(update, ctx))

    assert "Chinese Braised Chicken" in sent[-1]
    assert llm.complete_calls and not llm.vision_calls   # the text layer was used
    assert repo.list_recipes() == []             # nothing written before Save

    edits, _ = _tap(bot, _save_button(kwargs))
    [saved] = repo.list_recipes()
    assert saved.title == "Chinese Braised Chicken with Mushrooms"
    assert saved.user_vetted                     # the household chose it
    assert repo.covers == [(f"page-{saved.id}", 9000, "image/jpeg")]
    assert repo.originals == []                  # the PDF has its link; only photos are kept
    assert "Saved" in edits[-1]


def test_the_uploaded_pdf_does_not_outlive_the_parse(monkeypatch):
    from monica.ingestion import llm_import

    seen = []

    def fake_prepare(pdf, llm, *, title_hint=None):
        seen.append((pdf, pdf.exists(), title_hint))
        raise ValueError("stop here")

    monkeypatch.setattr(llm_import, "prepare_pdf", fake_prepare)
    update, ctx, sent, _ = _update(document=_pdf_doc("../../etc/x.pdf"), caption="Mom's chicken",
                                   file_bytes=b"%PDF")
    asyncio.run(_bot(llm=FakeLLM()).on_document(update, ctx))

    [(path, existed, hint)] = seen
    assert existed and path.name == "x.pdf"      # no path from the sender is followed
    assert hint == "Mom's chicken"
    assert not path.exists()
    assert "stop here" in sent[-1]


def test_a_cover_that_fails_is_mentioned_but_the_recipe_is_saved(monkeypatch):
    from monica.ingestion import llm_import

    monkeypatch.setattr(llm_import, "extract_cover_image", lambda pdf: (b"x" * 9000, "p.jpg", "image/jpeg"))
    repo = CoveringRepo(cover_ok=False)
    bot = _bot(repo, FakeLLM())
    update, ctx, _, kwargs = _update(document=_pdf_doc(), file_bytes=FIXTURE.read_bytes())
    asyncio.run(bot.on_document(update, ctx))
    edits, _ = _tap(bot, _save_button(kwargs))
    assert len(repo.list_recipes()) == 1
    assert "could not be set as its cover" in edits[-1]


def test_pdfs_need_the_llm_and_say_which_setting():
    update, ctx, sent, _ = _update(document=_pdf_doc())
    asyncio.run(_bot(llm=None).on_document(update, ctx))
    assert "MONICA_ANTHROPIC_API_KEY" in sent[-1]


def test_other_files_and_oversized_pdfs_are_refused_before_downloading():
    for doc, expected in [
        (_pdf_doc("notes.docx", mime="application/msword"), "not from that kind of file"),
        (_pdf_doc(size=25 * 1024 * 1024), "20 MB"),
    ]:
        update, ctx, sent, _ = _update(document=doc)
        ctx.bot.get_file = None  # any download attempt would crash
        asyncio.run(_bot(llm=FakeLLM()).on_document(update, ctx))
        assert expected in sent[-1]


# -- staging and saving ------------------------------------------------------


def _result(recipe_id="new-dish", title="New Dish"):
    recipe = loader.load_recipes()[0].model_copy(update={"id": recipe_id, "title": title})
    return IngestionResult(recipe=recipe, method="test", needs_review=False, warnings=[])


def test_a_recipe_already_in_the_library_is_never_offered_save(monkeypatch):
    existing = loader.load_recipes()[0].model_copy(update={"times_cooked": 7})
    repo = CoveringRepo([existing])
    monkeypatch.setattr(web, "ingest_url", lambda url, llm=None: _result(existing.id, existing.title))
    bot = _bot(repo)
    update, ctx, sent, kwargs = _update(text="https://example.com/recipe")
    asyncio.run(bot.on_url(update, ctx))
    assert "already in your library" in sent[-1]
    labels = [b.text for row in kwargs[-1]["reply_markup"].inline_keyboard for b in row]
    assert labels == ["Replace", "Discard"]        # see tests/test_replace.py
    assert repo.get_recipe(existing.id).times_cooked == 7


def test_a_failed_save_keeps_the_recipe_staged_with_its_button(monkeypatch):
    class Flaky(CoveringRepo):
        fail = True

        def upsert_recipe(self, recipe):
            if self.fail:
                self.fail = False
                raise TimeoutError("notion timed out")
            return super().upsert_recipe(recipe)

    repo = Flaky()
    monkeypatch.setattr(web, "ingest_url", lambda url, llm=None: _result())
    bot = _bot(repo)
    update, ctx, _, kwargs = _update(text="https://example.com/recipe")
    asyncio.run(bot.on_url(update, ctx))

    edits, markups = _tap(bot, _save_button(kwargs))
    assert "notion timed out" in edits[-1]
    assert markups[-1] is not None
    edits, _ = _tap(bot, _save_button(kwargs))
    assert "Saved" in edits[-1] and len(repo.list_recipes()) == 1


def test_links_and_photos_are_parsed_off_the_event_loop(monkeypatch):
    from monica.ingestion import vision

    threads = []

    def parse(*a, **k):
        threads.append(threading.current_thread() is threading.main_thread())
        return _result()

    monkeypatch.setattr(web, "ingest_url", parse)
    monkeypatch.setattr(vision, "ingest_image", parse)
    bot = _bot(llm=FakeLLM())

    update, ctx, sent, _ = _update(text="https://example.com/recipe")
    asyncio.run(bot.on_url(update, ctx))
    update, ctx, sent, _ = _update(photo=[SimpleNamespace(file_id="p")], file_bytes=b"jpg")
    asyncio.run(bot.on_photo(update, ctx))

    assert threads == [False, False]
    assert "New Dish" in sent[-1]


def test_an_unparseable_link_suggests_the_pdf_route(monkeypatch):
    def fail(url, llm=None):
        raise RuntimeError("no recipe found")

    monkeypatch.setattr(web, "ingest_url", fail)
    update, ctx, sent, _ = _update(text="https://example.com/recipe")
    asyncio.run(_bot(llm=FakeLLM()).on_url(update, ctx))
    assert "no recipe found" in sent[-1] and "PDF" in sent[-1]


def test_strangers_cannot_send_pdfs():
    update, ctx, sent, _ = _update(document=_pdf_doc())
    update.effective_chat.id = 999
    asyncio.run(_bot(llm=FakeLLM()).on_document(update, ctx))
    assert sent == []


# -- health ------------------------------------------------------------------


def test_anthropic_check_warns_without_a_key_and_on_a_rejected_one():
    assert check_anthropic("", "m").status is Status.WARN

    class Rejecting:
        class models:
            @staticmethod
            def retrieve(model):
                raise PermissionError("invalid x-api-key")

    check = check_anthropic("sk-bad", "m", client=Rejecting())
    assert check.status is Status.WARN and "invalid x-api-key" in check.detail
    assert "MONICA_ANTHROPIC_API_KEY" in check.fix


def test_anthropic_check_passes_when_the_model_is_found():
    client = SimpleNamespace(models=SimpleNamespace(retrieve=lambda model: {"id": model}))
    assert check_anthropic("sk", "claude-haiku", client=client).status is Status.OK


# -- the photo a recipe was read from -----------------------------------------


def _photo_flow(monkeypatch, repo):
    from monica.ingestion import vision

    monkeypatch.setattr(vision, "ingest_image", lambda *a, **k: _result("nonna-ragu", "Nonna's Ragu"))
    bot = _bot(repo, FakeLLM())
    update, ctx, _, kwargs = _update(photo=[SimpleNamespace(file_id="p")], file_bytes=b"cookbook page")
    asyncio.run(bot.on_photo(update, ctx))
    return bot, kwargs


def test_a_recipe_read_from_a_photo_keeps_the_photo_on_its_page(monkeypatch):
    repo = CoveringRepo()
    bot, kwargs = _photo_flow(monkeypatch, repo)
    edits, _ = _tap(bot, _save_button(kwargs))
    assert repo.originals == [("page-nonna-ragu", b"cookbook page", "image/jpeg")]
    assert repo.covers == []                     # a page of print is not a gallery tile
    assert "Saved" in edits[-1] and "could not" not in edits[-1]
    assert bot._originals == {}


def test_a_photo_that_cannot_be_attached_says_to_keep_it(monkeypatch):
    repo = CoveringRepo(cover_ok=False)
    bot, kwargs = _photo_flow(monkeypatch, repo)
    edits, _ = _tap(bot, _save_button(kwargs))
    assert len(repo.list_recipes()) == 1
    assert "keep it" in edits[-1]


def test_discarding_a_photo_recipe_forgets_the_photo(monkeypatch):
    bot, kwargs = _photo_flow(monkeypatch, CoveringRepo())
    _tap(bot, kwargs[-1]["reply_markup"].inline_keyboard[0][1].callback_data)
    assert bot._originals == {}


def test_notion_puts_the_photo_under_a_heading_in_the_page_body():
    from monica.integrations.notion.repository import ORIGINAL_HEADING, NotionRecipeRepository
    from tests.test_notion_repository import FakeNotion

    client = FakeNotion()
    sent = []
    client.file_uploads = SimpleNamespace(
        create=lambda **kw: {"id": "up-1"},
        send=lambda file_upload_id, file: sent.append((file_upload_id, file[0], file[2])),
    )
    covers = []
    client.pages.update = lambda **kw: covers.append(kw)
    client.blocks_by_page["page-1"] = [{"type": "bulleted_list_item"}]

    assert NotionRecipeRepository(client, "recipes-db").attach_original(
        "page-1", b"jpg", "recipe-photo.jpg", "image/jpeg")

    assert sent == [("up-1", "recipe-photo.jpg", "image/jpeg")]
    heading, image = client.blocks_by_page["page-1"][1:]
    assert heading["heading_2"]["rich_text"][0]["text"]["content"] == ORIGINAL_HEADING
    assert image["image"] == {"type": "file_upload", "file_upload": {"id": "up-1"}}
    assert covers == []                          # not the cover
