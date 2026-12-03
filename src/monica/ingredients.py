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


#: Words that name a protein, and which protein they name.
_PROTEIN_WORDS: dict[str, str] = {
    "chicken": "chicken", "turkey": "turkey",
    "beef": "beef", "steak": "beef", "chuck": "beef", "brisket": "beef",
    "pork": "pork", "bacon": "pork", "pancetta": "pork", "prosciutto": "pork",
    "ham": "pork", "sausage": "pork", "chorizo": "pork", "lap cheong": "pork",
    "salmon": "fish", "cod": "fish", "tuna": "fish", "trout": "fish",
    "halibut": "fish", "tilapia": "fish", "snapper": "fish",
    # Bare "fish" too: NYT writes "4 white fish fillets". Fish sauce and fish
    # stock are stripped before matching, and \b keeps "shellfish" out.
    "fish": "fish", "haddock": "fish", "hake": "fish", "sea bass": "fish",
    "shrimp": "shellfish", "prawn": "shellfish", "crab": "shellfish",
    "scallop": "shellfish", "clam": "shellfish", "mussel": "shellfish",
    "tofu": "tofu", "bean curd": "tofu", "tempeh": "tofu",
    "egg": "egg",
    "lentil": "legume", "chickpea": "legume", "black bean": "legume",
    "white bean": "legume", "cannellini": "legume", "kidney bean": "legume",
}

#: Phrases containing a protein word that are not that protein. Fish sauce does
#: not make a dish pescatarian, and egg noodles are not eggs.
_PROTEIN_FALSE_FRIENDS = (
    "fish sauce", "oyster sauce", "egg noodle", "chicken stock", "chicken broth",
    "chicken bouillon", "beef stock", "beef broth", "chicken powder", "dashi",
    "anchovy paste", "shrimp paste", "bean curd stick", "black bean sauce",
    "black bean paste", "egg white", "egg wash", "beef bouillon",
)

#: Stock, broth and bouillon name an animal without containing a portion of it.
#: Written as a pattern rather than literals because the phrasing varies -
#: "chicken stock", "chicken or vegetable broth", "beef bouillon base".
_STOCK = re.compile(
    r"\b(?:chicken|beef|turkey|pork|fish|vegetable)\b"
    r"(?:\s+or\s+\w+)?\s+(?:stock|broth|bouillon|base|concentrate)",
    re.IGNORECASE,
)

#: Usually along for the ride when a real meat is present.
_SECONDARY_PROTEINS = {"egg", "legume"}


def infer_proteins(ingredients) -> list[str]:
    """Work out a recipe's protein from its ingredient list.

    Imported recipes arrive with none, and a recipe with no protein is not a
    dinner - so 22 imports sat unusable waiting for a human to fill this in.
    Ingredient names answer the question in almost every case.

    Egg and legumes drop out when a real meat is present: the egg in a fried
    rice is a binder, not the reason you are eating it.
    """
    found: list[str] = []
    for ingredient in ingredients:
        name = getattr(ingredient, "name", str(ingredient)).lower()
        raw = getattr(ingredient, "raw_text", "").lower()
        haystack = f"{name} {raw}"
        for phrase in _PROTEIN_FALSE_FRIENDS:
            haystack = haystack.replace(phrase, " ")
        haystack = _STOCK.sub(" ", haystack)

        hits: list[tuple[int, str]] = []
        for word, protein in _PROTEIN_WORDS.items():
            match = re.search(rf"\b{re.escape(word)}", haystack)
            if match:
                hits.append((match.start(), protein))
        if not hits:
            continue
        hits.sort()

        # "1 lb ground pork (or chicken, turkey, beef)" names one protein and
        # three substitutions. Counting all four would wreck variety scoring,
        # so an alternatives list keeps only what comes first.
        if re.search(r"\bor\b", haystack):
            hits = hits[:1]

        for _, protein in hits:
            if protein not in found:
                found.append(protein)

    mains = [p for p in found if p not in _SECONDARY_PROTEINS]
    return mains or found


#: Sites that cook one cuisine. A recipe's origin is better evidence than
#: guessing from ingredients, which confuses soy sauce for a nationality.
_CUISINE_BY_DOMAIN = {
    "thewoksoflife.com": "chinese",
    "omnivorescookbook.com": "chinese",
    "redhousespice.com": "chinese",
    "justonecookbook.com": "japanese",
    "maangchi.com": "korean",
    "hungryhuy.com": "vietnamese",
    "rasamalaysia.com": "asian_other",
}

#: Dish names that place themselves regardless of where the recipe came from.
_CUISINE_BY_DISH = (
    (("japchae", "bibimbap", "bulgogi", "gochujang", "kimchi", "tteokbokki"), "korean"),
    (("pad krapow", "pad thai", "tom yum", "massaman", "thai basil", "larb"), "thai"),
    (("pho", "banh mi", "bun cha", "nuoc cham"), "vietnamese"),
    (("ramen", "udon", "donburi", "katsu", "miso soup", "teriyaki", "japanese"), "japanese"),
    (("mapo", "lo mein", "chow mein", "fried rice", "stir-fry", "stir fry",
      "dan dan", "kung pao", "char siu", "wonton", "zha cai"), "chinese"),
    (("curry", "masala", "tikka", "dal", "biryani"), "indian"),
    (("taco", "burrito", "enchilada", "quesadilla", "salsa"), "mexican"),
    (("pasta", "risotto", "gnocchi", "pesto", "parmigiana"), "italian"),
)


def infer_cuisine(title: str, source_url: str | None = None) -> str | None:
    """Best guess at a recipe's cuisine, or None to leave it unset.

    Imported recipes default to "other", which quietly costs them the
    household's Asian-cuisine preference and keeps them out of plans - 22
    imports were eligible but never chosen for exactly this reason.

    The dish name wins over the domain: The Woks of Life publishes Thai basil
    chicken, and it is not Chinese because of where it was posted.
    """
    name = (title or "").lower()
    for markers, cuisine in _CUISINE_BY_DISH:
        if any(marker in name for marker in markers):
            return cuisine

    host = ""
    if source_url:
        host = re.sub(r"^https?://(www\.)?", "", str(source_url)).split("/")[0].lower()
    return _CUISINE_BY_DOMAIN.get(host)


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
