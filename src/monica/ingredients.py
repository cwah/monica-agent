"""What is actually available, when, and from where.

Seasonality used to be a hard filter on a recipe's declared `seasons` list,
which excluded 6 of 15 recipes from every autumn week. That was too blunt for
two reasons:

- A "summer" recipe is usually only summer-dependent in one or two ingredients,
  and those often have a perfectly good frozen version. Corn is the obvious
  case: frozen corn in October is better than fresh corn in October.
- Most produce in a US supermarket is year-round. Tomatoes and broccoli are not
  seasonal in any way that should stop you cooking.

So difficulty is computed from the ingredients, not from a label, and only the
genuinely season-bound ones count against a recipe.

`SPECIALTY` is a separate axis: items a Whole Foods may not carry, bought at an
Asian grocery or online. They keep for months, so they belong on a stock-up list
rather than a weekly shop - and crucially they must not make a recipe look
expensive to cook.
"""

from __future__ import annotations

import re

from .models import Season

#: Available and decent all year in a US supermarket. Never counts against a
#: recipe's seasonality.
YEAR_ROUND: frozenset[str] = frozenset({
    "onion", "yellow onion", "red onion", "shallot", "scallion", "leek",
    "garlic", "ginger", "carrot", "celery", "potato", "russet potato",
    "yukon gold potato", "sweet potato", "cabbage", "napa cabbage", "coleslaw",
    "broccoli", "cauliflower", "mushroom", "shiitake", "cremini", "button mushroom",
    "bell pepper", "tomato", "cherry tomato", "cucumber", "zucchini",
    "lemon", "lime", "orange", "apple", "banana", "avocado",
    "spinach", "kale", "chard", "lettuce", "arugula", "bok choy", "radish",
    "cilantro", "parsley", "mint", "basil", "dill", "thyme", "rosemary",
    "chile", "serrano", "jalapeno", "bean sprout", "snap pea", "snow pea",
})

#: Produce whose frozen version is genuinely as good for cooking. A recipe
#: calling for these is not season-bound - swap and move on.
FROZEN_SWAPPABLE: frozenset[str] = frozenset({
    "corn", "sweet corn", "corn kernel", "pea", "peas", "green pea",
    "spinach", "green bean", "edamame", "lima bean", "mixed vegetable",
    "broccoli", "cauliflower", "okra", "artichoke", "butternut squash",
    "berry", "blueberry", "raspberry", "mango", "pearl onion",
})

#: Genuinely season-bound: poor or absent out of season, no frozen substitute
#: that works in the dish. These are the only things that count against a recipe.
SEASON_BOUND: dict[str, tuple[Season, ...]] = {
    "peach": (Season.SUMMER,),
    "nectarine": (Season.SUMMER,),
    "apricot": (Season.SUMMER,),
    "plum": (Season.SUMMER,),
    "cherry": (Season.SUMMER,),
    "fig": (Season.SUMMER, Season.FALL),
    "watermelon": (Season.SUMMER,),
    "heirloom tomato": (Season.SUMMER,),
    "corn on the cob": (Season.SUMMER,),
    "asparagus": (Season.SPRING,),
    "ramp": (Season.SPRING,),
    "fava": (Season.SPRING,),
    "rhubarb": (Season.SPRING,),
    "persimmon": (Season.FALL,),
    "delicata": (Season.FALL, Season.WINTER),
    "kabocha": (Season.FALL, Season.WINTER),
    "parsnip": (Season.FALL, Season.WINTER),
    "brussels sprout": (Season.FALL, Season.WINTER),
}

#: Long shelf life, often not stocked by a Whole Foods. Bought occasionally at
#: an Asian grocery or online, and listed separately from the weekly shop.
SPECIALTY: frozenset[str] = frozenset({
    "gochujang", "gochugaru", "doenjang", "doubanjiang", "ssamjang",
    "shaoxing", "mirin", "sake", "dashi", "kombu", "bonito", "katsuobushi",
    "oyster sauce", "hoisin", "black vinegar", "chinkiang", "sichuan peppercorn",
    "chili crisp", "xo sauce", "sambal", "tamarind", "galangal", "kaffir",
    "curry roux", "golden curry", "japanese curry",
    "dangmyeon", "sweet potato noodle", "soba", "udon", "rice noodle",
    "ramen noodle", "lo mein", "rice vermicelli", "wonton wrapper",
    "dried shiitake", "wood ear", "lily flower", "tofu puff", "fried shallot",
    "furikake", "nori", "panko", "white miso", "red miso", "fish sauce",
    "coconut milk", "palm sugar", "rice wine", "black bean sauce",
})


def _variants(term: str) -> tuple[str, ...]:
    return (term, term + "s", term + "es")


def _is_head(name: str, terms) -> list[str]:
    """Match a produce term as the *head noun* of an ingredient name.

    English puts the head noun last - "fresh corn kernels", "baby spinach",
    "cherry tomatoes" - so matching the end of the name avoids the trap that
    prefix matching falls into: "pea" inside "peaches", or "corn" inside "corn
    tortilla chips", neither of which is the thing named.
    """
    cleaned = name.strip().lower()
    # The term must be the whole name or a whole trailing word - otherwise
    # "chickpeas" reads as "peas" and "blackberry" as "berry".
    return [
        t for t in terms
        if any(cleaned == v or cleaned.endswith(" " + v) for v in _variants(t))
    ]


def _contains(name: str, terms) -> list[str]:
    """Match a distinctive term anywhere in the name.

    Used only for specialty items, where the words are specific enough that a
    false positive is unlikely - "dangmyeon" leads its name rather than ending
    it, so head matching would miss it.
    """
    cleaned = name.lower()
    return [t for t in terms if re.search(rf"\b{re.escape(t)}(?:e?s)?\b", cleaned)]


def is_specialty(ingredient_name: str) -> bool:
    """True for shelf-stable items a mainstream grocer may not carry."""
    return bool(_contains(ingredient_name, SPECIALTY))


def is_frozen_swappable(ingredient_name: str) -> bool:
    return bool(_is_head(ingredient_name, FROZEN_SWAPPABLE))


def season_friction(recipe, season: Season) -> tuple[float, list[str]]:
    """How hard this recipe is to cook well in `season`.

    Returns (0.0-1.0, offending ingredient names). Zero means nothing in the
    recipe is season-bound - the overwhelmingly common case, and the point.

    Only ingredients in SEASON_BOUND count, and only when the current season is
    not one of theirs. Anything year-round or frozen-swappable is free.
    """
    offenders: list[str] = []
    for ingredient in getattr(recipe, "ingredients", []):
        name = ingredient.name
        if _is_head(name, YEAR_ROUND) or _is_head(name, FROZEN_SWAPPABLE):
            continue
        for bound in _is_head(name, SEASON_BOUND):
            if season not in SEASON_BOUND[bound]:
                offenders.append(ingredient.name)
                break

    if not offenders:
        return 0.0, []
    # Two season-bound ingredients is already a dish built around them.
    return min(1.0, len(offenders) / 2), offenders


def frozen_swaps(recipe) -> list[str]:
    """Ingredients that could be bought frozen instead of fresh."""
    return [
        i.name for i in getattr(recipe, "ingredients", [])
        if is_frozen_swappable(i.name)
    ]
