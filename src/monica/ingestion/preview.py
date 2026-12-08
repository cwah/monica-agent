"""A recipe page's own preview image (og:image), for the gallery cover.

The image a site picks for link previews is its hero shot of the dish, at full
resolution - usually better than the photo embedded in a printed PDF, which is
whatever size the print layout squeezed it to.

Reading it means fetching the article page once, so the site's robots.txt is
honoured first - for Monica's own user agent *and* for Anthropic's crawler
tokens, because Monica is an AI tool and a site that has asked those not to
fetch it (The Woks of Life, RecipeTin Eats) has asked Monica too. A refused or
unreachable page is a note, never an error: the caller falls back to the PDF's
own photo. NYT Cooking pages are never fetched at all (see CLAUDE.md).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

log = logging.getLogger(__name__)

USER_AGENT = "Monica/0.1 (personal meal planner)"
#: Every agent token whose robots.txt rules apply to Monica.
AGENT_TOKENS = ("Monica", "anthropic-ai", "Claude-Web", "ClaudeBot", "Claude-User")

_OG_IMAGE = (
    re.compile(
        r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)',
        re.IGNORECASE,
    ),
    re.compile(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)',
        re.IGNORECASE,
    ),
)

#: A printed PDF often carries only the recipe plugin's print URL
#: (/wprm_print/...), whose page has no og:image - but it does show the
#: recipe photo, as a small WordPress thumbnail ("...-150x150.jpg").
_WPRM_IMAGE = re.compile(
    r'class="wprm-recipe-image[^"]*"[^>]*>\s*<img[^>]+src=["\']([^"\']+)', re.IGNORECASE
)
#: WordPress names a resized copy "<original>-<w>x<h>.<ext>"; the original
#: is the same name without the size.
_WP_SIZE = re.compile(r"-\d+x\d+(?=\.\w+$)")

#: (status code, body). Injectable so tests never touch the network.
Getter = Callable[[str], tuple[int, str]]


def _http_get(url: str) -> tuple[int, str]:
    import httpx

    response = httpx.get(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
                         timeout=15, follow_redirects=True)
    return response.status_code, response.text


def find_og_image(html: str, page_url: str) -> str | None:
    for pattern in _OG_IMAGE:
        match = pattern.search(html)
        if match:
            image = urljoin(page_url, match.group(1).strip().replace("&amp;", "&"))
            return image if image.startswith(("http://", "https://")) else None
    return None


def find_recipe_card_image(html: str, page_url: str) -> str | None:
    """The full-size original of a WP Recipe Maker card's thumbnail."""
    match = _WPRM_IMAGE.search(html)
    if not match:
        return None
    image = urljoin(page_url, match.group(1).strip().replace("&amp;", "&"))
    return _WP_SIZE.sub("", image) if image.startswith(("http://", "https://")) else None


def allowed_by_robots(url: str, get: Getter | None = None) -> tuple[bool, str]:
    """Whether every token in `AGENT_TOKENS` may fetch `url`.

    No robots.txt (404) allows everything; one that refuses us (401/403)
    disallows everything, as the robots.txt standard says; one that cannot be
    read at all is treated as a refusal - when unsure, do not fetch.
    """
    get = get or _http_get
    parts = urlsplit(url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    try:
        status, body = get(robots_url)
    except Exception as exc:  # noqa: BLE001 - unreachable robots.txt: do not fetch
        return False, f"could not read robots.txt ({type(exc).__name__})"
    if status in (401, 403):
        return False, f"robots.txt refused us (HTTP {status})"
    if status >= 500:
        return False, f"robots.txt unavailable (HTTP {status})"
    if status >= 400:
        return True, "no robots.txt"
    rules = RobotFileParser()
    rules.parse(body.splitlines())
    refused = [token for token in AGENT_TOKENS if not rules.can_fetch(token, url)]
    if refused:
        return False, f"the site asks {refused[0]} not to fetch it"
    return True, "allowed"


def preview_image(url: str | None, *, get: Getter | None = None) -> tuple[str | None, str]:
    """(image url, note). The note says why there is none."""
    if not url or not url.startswith(("http://", "https://")):
        return None, "no source link"
    host = urlsplit(url).netloc.lower()
    if host.endswith("nytimes.com"):
        return None, "NYT pages are never fetched"
    get = get or _http_get
    ok, note = allowed_by_robots(url, get)
    if not ok:
        return None, note
    try:
        status, html = get(url)
    except Exception as exc:  # noqa: BLE001 - a page that will not load is a note
        return None, f"request failed: {type(exc).__name__}"
    if status != 200:
        return None, f"HTTP {status}"
    image = find_og_image(html, url)
    if image:
        return image, "ok"
    card = find_recipe_card_image(html, url)
    if card is None:
        return None, "no preview image on the page"
    # Guessed from the thumbnail's name, so check it exists before using it:
    # a broken cover is worse than the PDF's own photo. Same site, same rules.
    if not allowed_by_robots(card, get)[0]:
        return None, "the full-size recipe photo is not allowed to be fetched"
    try:
        status, _ = get(card)
    except Exception as exc:  # noqa: BLE001
        return None, f"recipe photo request failed: {type(exc).__name__}"
    return (card, "ok (recipe card photo)") if status == 200 else (None, f"recipe photo HTTP {status}")
