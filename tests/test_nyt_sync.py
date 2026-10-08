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
