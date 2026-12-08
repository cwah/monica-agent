"""The recipe page's own preview image as the gallery cover, within robots.txt."""

from __future__ import annotations

from pathlib import Path

from monica.ingestion import llm_import, preview
from monica.ingestion.preview import allowed_by_robots, find_og_image, preview_image
from tests.test_pdf_ingestion import FIXTURE, FakeLLM

PAGE = "https://site.example/braised-chicken/"
HTML = '<html><head><meta property="og:image" content="/wp/uploads/chicken-1200.jpg"></head></html>'

#: The Woks of Life's robots.txt, as served (trimmed).
WOKS = """User-agent: *
Disallow: /cdn-cgi/

User-agent: anthropic-ai
Disallow: /
User-agent: Claude-Web
Disallow: /
"""


def site(robots=(200, "User-agent: *\nDisallow: /wp-admin/\n"), page=(200, HTML)):
    seen = []

    def get(url):
        seen.append(url)
        return robots if url.endswith("/robots.txt") else page

    return get, seen


def test_the_page_image_is_found_and_made_absolute():
    get, seen = site()
    assert preview_image(PAGE, get=get) == ("https://site.example/wp/uploads/chicken-1200.jpg", "ok")
    assert seen == ["https://site.example/robots.txt", PAGE]      # robots first


def test_a_site_that_asks_anthropics_agents_not_to_fetch_is_not_fetched():
    get, seen = site(robots=(200, WOKS))
    image, note = preview_image(PAGE, get=get)
    assert image is None and "anthropic-ai" in note
    assert seen == ["https://site.example/robots.txt"]            # the page never requested


def test_robots_that_cannot_be_read_mean_no_fetch_but_a_missing_one_allows():
    assert not allowed_by_robots(PAGE, site(robots=(403, ""))[0])[0]
    assert not allowed_by_robots(PAGE, site(robots=(503, ""))[0])[0]

    def unreachable(url):
        raise TimeoutError

    assert not allowed_by_robots(PAGE, unreachable)[0]
    assert allowed_by_robots(PAGE, site(robots=(404, ""))[0]) == (True, "no robots.txt")


def test_nyt_pages_and_missing_links_are_never_fetched():
    get, seen = site()
    assert preview_image("https://cooking.nytimes.com/recipes/1024312-x", get=get)[0] is None
    assert preview_image(None, get=get)[0] is None
    assert seen == []


def test_no_preview_or_a_failed_page_is_a_note():
    assert preview_image(PAGE, get=site(page=(200, "<html></html>"))[0]) == (
        None, "no preview image on the page")
    assert preview_image(PAGE, get=site(page=(404, ""))[0]) == (None, "HTTP 404")


def test_og_image_in_either_attribute_order():
    reversed_order = '<meta content="https://cdn.example/a.jpg?w=1&amp;h=2" property="og:image">'
    assert find_og_image(reversed_order, PAGE) == "https://cdn.example/a.jpg?w=1&h=2"


def test_a_pdf_takes_the_page_image_and_skips_the_embedded_photo(monkeypatch):
    monkeypatch.setattr(llm_import, "extract_source_url", lambda pdf: PAGE)
    monkeypatch.setattr(preview, "_http_get", site()[0])
    prepared = llm_import.prepare_pdf(Path(FIXTURE), FakeLLM())
    assert str(prepared.result.recipe.cover_image_url) == "https://site.example/wp/uploads/chicken-1200.jpg"
    assert prepared.cover is None


def test_a_refused_page_falls_back_to_the_pdfs_own_photo(monkeypatch):
    monkeypatch.setattr(llm_import, "extract_source_url", lambda pdf: PAGE)
    monkeypatch.setattr(llm_import, "extract_cover_image", lambda pdf: (b"x" * 9000, "p.jpg", "image/jpeg"))
    monkeypatch.setattr(preview, "_http_get", site(robots=(200, WOKS))[0])
    prepared = llm_import.prepare_pdf(Path(FIXTURE), FakeLLM())
    assert prepared.result.recipe.cover_image_url is None
    assert prepared.cover[1] == "p.jpg" and "anthropic-ai" in prepared.cover_note


PRINT_PAGE = "https://site.example/wprm_print/47112"
PRINT_HTML = ('<div class="wprm-recipe-image wprm-block-image-normal"><img width="150" '
              'src="https://site.example/wp-content/uploads/2023/09/Lentil-Soup-main-2-276x276.jpg" '
              'class="skip-lazy"></div>')


def test_a_print_page_yields_the_full_size_recipe_card_photo():
    full = "https://site.example/wp-content/uploads/2023/09/Lentil-Soup-main-2.jpg"
    get, seen = site(page=(200, PRINT_HTML))
    assert preview_image(PRINT_PAGE, get=get) == (full, "ok (recipe card photo)")
    assert seen[-1] == full                                       # checked before use


def test_a_full_size_photo_that_does_not_exist_is_not_used():
    def get(url):
        if url.endswith("robots.txt"):
            return 404, ""
        return (200, PRINT_HTML) if url == PRINT_PAGE else (404, "")

    image, note = preview_image(PRINT_PAGE, get=get)
    assert image is None and "404" in note
