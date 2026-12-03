"""Spot a recipe that is probably already in the library under another name.

An exact duplicate (same slug) is refused outright before this runs. This
catches the near ones: the same dish saved from another site, a PDF of a page
already imported by link, or "Chicken & Broccoli" next to "Chicken and
Broccoli". It only ever *asks* - the bot shows the match and the human decides,
because two recipes can sound alike and still both be worth keeping.

Tuned against the real library (73 recipes, 2026-12-03): of its 2,628 pairs,
one is flagged ("Tofu and Broccoli" / "10-Minute Broccoli Tofu Bowls"), while
every reworded title tried finds its original. `tests/test_duplicates.py` keeps
that library's titles, so a threshold change is checked against real data.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

#: Words that say nothing about which dish it is.
_FILLER = frozenset({
    "a", "an", "and", "the", "with", "in", "of", "on", "or",
    "easy", "quick", "best", "simple", "recipe", "style", "homemade", "classic",
    "minute", "one", "pot",
})

#: Share of title words in common (Jaccard) at which two titles are "similar".
#: 0.6 also flagged Black Pepper Chicken against Turmeric-Black Pepper Chicken
#: With Asparagus, and two different butternut squash pastas: distinct dishes.
WORD_OVERLAP = 0.65
#: Character similarity of the sorted words, for spellings ("stirfry").
SPELLING = 0.9


@dataclass(frozen=True)
class Similar:
    id: str
    title: str
    reason: str


def title_words(title: str) -> frozenset[str]:
    """The words that identify the dish: lowercased, filler and asides dropped,
    plurals folded ("Sprouts" = "sprout")."""
    text = title.lower().replace("&", " and ").replace("+", " and ")
    # "(Easy Gai Pad Krapow)" restates the dish in other words; left in, it
    # halves the overlap with the plain name.
    text = re.sub(r"\(.*?\)", " ", text)
    words = set()
    for word in re.findall(r"[a-z]+", text):
        if word in _FILLER:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        words.add(word)
    return frozenset(words)


def _same_source(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False

    def key(url: str) -> str:
        parts = urlsplit(url.strip().lower())
        host = parts.netloc.removeprefix("www.")
        path = parts.path.rstrip("/")
        if host == "cooking.nytimes.com":
            # /recipes/1024312-name-slug: the number is the recipe; the slug
            # can change when NYT retitles it.
            match = re.match(r"/recipes/(\d+)", path)
            if match:
                return f"{host}/recipes/{match.group(1)}"
        return host + path

    return key(a) == key(b)


def _title_score(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    overlap = len(a & b) / len(a | b)
    spelling = difflib.SequenceMatcher(None, " ".join(sorted(a)), " ".join(sorted(b))).ratio()
    return max(overlap if overlap >= WORD_OVERLAP else 0.0, spelling if spelling >= SPELLING else 0.0)


def find_similar(recipe, library, *, limit: int = 3) -> list[Similar]:
    """Library entries that look like `recipe`, most likely first.

    `library` holds anything with `id`, `title` and `source_url` - a
    `RecipeSummary` index is enough. The recipe's own id is skipped.
    """
    words = title_words(recipe.title)
    url = str(recipe.source_url) if recipe.source_url else None
    scored: list[tuple[float, Similar]] = []
    for other in library:
        if other.id == recipe.id:
            continue
        if _same_source(url, other.source_url):
            scored.append((2.0, Similar(other.id, other.title, "same source link")))
            continue
        score = _title_score(words, title_words(other.title))
        if score:
            scored.append((score, Similar(other.id, other.title, "similar name")))
    scored.sort(key=lambda pair: (-pair[0], pair[1].title))
    return [similar for _, similar in scored[:limit]]
