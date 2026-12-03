"""NYT note syncing, against a fake transport.

The behaviour that matters is the difference between "no notes" and "could not
tell" - conflating them is how a sync deletes real data.
"""

from __future__ import annotations

import httpx
import pytest

from monica.ingestion.nyt import (
    NotAuthenticated,
    NytCookingClient,
    recipe_id_from_url,
)
from monica.ingestion.nyt_sync import messages, summarise, sync_notes
from monica.integrations.memory import InMemoryRecipeRepository
from monica.models.recipe import HouseholdModification
from monica.seed import loader


def client_for(handler) -> NytCookingClient:
    transport = httpx.MockTransport(handler)
    inner = httpx.Client(base_url="https://cooking.nytimes.com", transport=transport)
    return NytCookingClient("fake-cookie", client=inner)


def test_recipe_id_is_taken_from_the_url():
    assert recipe_id_from_url("https://cooking.nytimes.com/recipes/1025197-sheet-pan-japchae") == "1025197"
    assert recipe_id_from_url("https://example.com/something") is None
    assert recipe_id_from_url(None) is None


def test_notes_are_parsed_with_dates():
    def handler(request):
        return httpx.Response(200, json=[
            {"id": 1, "uid": 9, "recipe_id": 1025197, "body": "Use 1 lb beef",
             "created_at": 1786218451303},
        ])

    result = client_for(handler).private_notes("1025197")
    assert result.fetched
    assert len(result.notes) == 1
    assert result.notes[0].note == "Use 1 lb beef"
    assert result.notes[0].source == "nyt_private_note"
    assert result.notes[0].recorded_at is not None


def test_empty_array_means_genuinely_no_notes():
    result = client_for(lambda r: httpx.Response(200, json=[])).private_notes("1")
    assert result.fetched is True
    assert result.notes == []


def test_a_failure_is_not_reported_as_no_notes():
    """The whole point: fetched=False must be distinguishable from an empty list.

    Scraping could not tell these apart, and writing back the confusion would
    delete real notes.
    """
    result = client_for(lambda r: httpx.Response(500)).private_notes("1")
    assert result.fetched is False
    assert result.notes == []
    assert result.error


def test_html_instead_of_json_is_treated_as_a_failure():
    """A login page is served as HTML with a 200."""
    result = client_for(lambda r: httpx.Response(200, text="<!doctype html><html>")).private_notes("1")
    assert result.fetched is False
    assert "cookie" in (result.error or "").lower()


def test_network_error_is_caught():
    def handler(request):
        raise httpx.ConnectError("no route")

    result = client_for(handler).private_notes("1")
    assert result.fetched is False
    assert "request failed" in result.error


@pytest.mark.parametrize("status", [401, 403])
def test_expired_cookie_raises_rather_than_silently_skipping(status):
    with pytest.raises(NotAuthenticated):
        client_for(lambda r: httpx.Response(status)).private_notes("1")


def test_missing_cookie_is_refused_up_front():
    with pytest.raises(NotAuthenticated):
        NytCookingClient("")


def test_blank_bodies_are_dropped():
    def handler(request):
        return httpx.Response(200, json=[
            {"body": "  ", "created_at": 1786218451303},
            {"body": "real note", "created_at": 1786218451303},
        ])

    result = client_for(handler).private_notes("1")
    assert [n.note for n in result.notes] == ["real note"]


# --- cookie handling --------------------------------------------------------

def test_a_bare_token_is_given_its_cookie_name():
    """NYT-S values are base64 and contain '=' padding.

    Detecting a full header by looking for "=" therefore misfires on a bare
    token, sending it as a nameless cookie - a 403 indistinguishable from an
    expired session, which is exactly how this was found.
    """
    from monica.ingestion.nyt import cookie_header

    assert cookie_header("abc123==") == "NYT-S=abc123=="
    assert cookie_header("  abc123==  ") == "NYT-S=abc123=="


def test_a_complete_header_is_passed_through():
    from monica.ingestion.nyt import cookie_header

    assert cookie_header("NYT-S=abc==") == "NYT-S=abc=="
    assert cookie_header("nyt-s=abc; nyt-a=def") == "nyt-s=abc; nyt-a=def"


def test_requests_carry_a_referer():
    """The API returns 403 without one."""
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, json=[])

    transport = httpx.MockTransport(handler)
    inner = httpx.Client(
        base_url="https://cooking.nytimes.com",
        transport=transport,
        headers={"Referer": "https://cooking.nytimes.com/"},
    )
    NytCookingClient("tok", client=inner).private_notes("1")
    assert "cooking.nytimes.com" in seen.get("referer", "")


# --- library sync (shared by scripts/sync_nyt.py and the bot's /nyt) ---------


def _library(**by_nyt_id):
    """One recipe per keyword: NYT id -> existing notes. `None` id = non-NYT."""
    base = loader.load_recipes()[0]
    recipes = []
    for i, (nyt_id, notes) in enumerate(by_nyt_id.items()):
        url = None if nyt_id.startswith("plain") else f"https://cooking.nytimes.com/recipes/{nyt_id[1:]}-dish"
        recipes.append(base.model_copy(update={
            "id": f"r{i}", "title": f"Dish {nyt_id}", "source_url": url,
            "modifications": [HouseholdModification(note=n, source="notion") for n in notes],
        }))
    return InMemoryRecipeRepository(recipes)


def _notes_server(notes_by_id, *, fail=(), reject=()):
    def handler(request):
        rid = request.url.path.split("/")[4]
        if rid in reject:
            return httpx.Response(401)
        if rid in fail:
            return httpx.Response(500)
        return httpx.Response(200, json=[{"body": b, "created_at": 1786218451303}
                                         for b in notes_by_id.get(rid, [])])
    return client_for(handler)


def _notes(repo, rid):
    return [m.note for m in repo.get_recipe(rid).modifications]


def test_sync_adds_new_notes_and_keeps_existing_ones():
    repo = _library(n1=["Halve the soy"])
    report = sync_notes(repo, _notes_server({"1": ["Halve the soy", "Add more scallions"]}))

    assert _notes(repo, "r0") == ["Halve the soy", "Add more scallions"]
    assert report.notes_added == 1
    assert [m.note for m in report.outcomes[0].new_notes] == ["Add more scallions"]


def test_sync_skips_recipes_without_an_nyt_link():
    repo = _library(plain=[])
    report = sync_notes(repo, _notes_server({}))
    assert report.outcomes == []
    assert report.library_size == 1


def test_a_failed_fetch_leaves_the_recipe_alone():
    repo = _library(n1=["Keep me"])
    report = sync_notes(repo, _notes_server({}, fail={"1"}))
    assert _notes(repo, "r0") == ["Keep me"]
    assert report.count("failed") == 1


def test_an_expired_cookie_stops_the_sync_and_says_so():
    repo = _library(n1=[], n2=[])
    report = sync_notes(repo, _notes_server({"1": ["first"], "2": ["second"]}, reject={"2"}))

    assert report.auth_error
    assert _notes(repo, "r0") == ["first"]      # done before the rejection stands
    assert _notes(repo, "r1") == []
    assert "cookie" in summarise(report).lower()


def test_dry_run_writes_nothing():
    repo = _library(n1=[])
    report = sync_notes(repo, _notes_server({"1": ["new"]}), dry_run=True)
    assert report.notes_added == 1
    assert _notes(repo, "r0") == []


def test_a_rerun_is_a_no_op():
    repo = _library(n1=[])
    server = _notes_server({"1": ["½ lb beef"]})
    sync_notes(repo, server)
    report = sync_notes(repo, server)
    assert report.notes_added == 0
    assert report.count("unchanged") == 1


def test_summary_fits_in_one_telegram_message():
    repo = _library(**{f"n{i}": [] for i in range(60)})
    report = sync_notes(repo, _notes_server({str(i): ["x" * 200] * 3 for i in range(60)}))
    assert len(summarise(report)) <= 4096


def test_memory_repository_merges_notes_like_notion_does():
    """It used to keep only the existing side, so a sync looked like a no-op in
    tests while writing notes in production."""
    repo = _library(n1=["old"])
    recipe = repo.get_recipe("r0")
    repo.upsert_recipe(recipe.model_copy(update={
        "modifications": [HouseholdModification(note="new", source="nyt_private_note")],
    }))
    assert _notes(repo, "r0") == ["old", "new"]


# --- Recipe Box folder: what is on rotation but not in Monica ----------------

FOLDER = 137329882


def _item(rid, title=None, kind="recipe"):
    return {"id": int(rid), "name": title or f"Dish n{rid}", "type": kind,
            "url": f"https://cooking.nytimes.com/recipes/{rid}-dish"}


def _nyt_server(folder_items, *, notes=None, per_page=48, count=None, folder_status=200,
                folder_name="On Rotation"):
    """Notes and Recipe Box folder endpoints behind one fake transport."""
    seen_pages = []

    def handler(request):
        if "recipe_box_search" in request.url.path:
            if folder_status != 200:
                return httpx.Response(folder_status)
            assert request.url.params["collection_id"] == str(FOLDER)
            page = int(request.url.params["page"])
            seen_pages.append(page)
            chunk = folder_items[(page - 1) * per_page: page * per_page]
            return httpx.Response(200, json={
                "name": folder_name, "collectables": chunk,
                "collectables_count": len(folder_items) if count is None else count,
            })
        rid = request.url.path.split("/")[4]
        return httpx.Response(200, json=[{"body": b, "created_at": 1786218451303}
                                         for b in (notes or {}).get(rid, [])])

    client = client_for(handler)
    client.seen_pages = seen_pages
    return client


def test_a_folder_is_read_across_every_page():
    items = [_item(i) for i in range(1, 54)]           # 48 + 5
    client = _nyt_server(items)
    result = client.collection(FOLDER)
    assert result.fetched and len(result.recipes) == 53
    assert client.seen_pages == [1, 2]
    assert result.name == "On Rotation"


def test_a_short_folder_is_a_failure_not_a_smaller_folder():
    """If pages stop before the stated count, some recipes were never seen -
    reporting the rest would make the unseen ones look imported."""
    result = _nyt_server([_item(1), _item(2)], count=60).collection(FOLDER)
    assert result.fetched is False
    assert "60" in result.error


def test_a_failed_folder_fetch_is_reported_as_such():
    result = _nyt_server([], folder_status=500).collection(FOLDER)
    assert result.fetched is False and result.error


@pytest.mark.parametrize("status", [401, 403])
def test_an_expired_cookie_on_the_folder_raises(status):
    with pytest.raises(NotAuthenticated):
        _nyt_server([], folder_status=status).collection(FOLDER)


def test_only_recipes_are_listed_from_a_folder():
    items = [_item(1), {"id": 9, "type": "guide", "name": "How to braise"}]
    result = _nyt_server(items).collection(FOLDER)
    assert [s.id for s in result.recipes] == ["1"]


def test_missing_is_the_folder_minus_the_library():
    repo = _library(n1=[], plain=[])
    client = _nyt_server([_item(1), _item(7, "Zucchini Bake"), _item(5, "apple Cake")])
    report = sync_notes(repo, client, collection_id=FOLDER)
    assert [s.title for s in report.missing] == ["apple Cake", "Zucchini Bake"]


def test_no_folder_configured_means_no_folder_check():
    report = sync_notes(_library(n1=[]), _nyt_server([_item(7)]))
    assert report.collection is None
    assert len(messages(report)) == 1


def test_a_failed_folder_never_reads_as_nothing_missing():
    report = sync_notes(_library(n1=[]), _nyt_server([], folder_status=500), collection_id=FOLDER)
    text = "\n".join(m.text for m in messages(report))
    assert report.missing == []
    assert "Could not read" in text
    assert "are in Monica" not in text


def test_an_expired_cookie_on_the_folder_is_reported():
    """Notes can succeed and the folder still be refused; the chat must say so."""
    client = _nyt_server([], notes={"1": ["n"]}, folder_status=401)
    report = sync_notes(_library(n1=[]), client, collection_id=FOLDER)
    assert report.auth_error
    assert "cookie" in summarise(report).lower()


def test_a_long_missing_list_is_split_across_messages_with_every_recipe_offered():
    items = [_item(i, f"Recipe {i}") for i in range(1000, 1075)]
    report = sync_notes(_library(plain=[]), _nyt_server(items), collection_id=FOLDER)
    out = messages(report)[1:]
    assert [len(m.importable) for m in out] == [30, 30, 15]
    assert {s.id for m in out for s in m.importable} == {str(i) for i in range(1000, 1075)}
    assert "75 of 75" in out[0].text
    assert all(len(m.text) <= 4096 for m in out)


def test_everything_imported_says_so():
    report = sync_notes(_library(n1=[]), _nyt_server([_item(1)]), collection_id=FOLDER)
    assert "all 1 recipes are in Monica" in messages(report)[-1].text
    assert messages(report)[-1].importable == []
