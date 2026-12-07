"""Pairing a vegetable dish with a main that is all protein.

Pork chops, an oven pork tenderloin, chimichurri chicken: good dinners with
nothing green in them. The library also has the other half - a tomato and egg
stir-fry, tofu and broccoli, a little gem salad - which can never anchor a
dinner on their own (the salads have no protein at all) and so were never
planned. Pairing puts the two together.

Both judgements are made from the ingredient *names*, not the grocery
category: categories come from the parser and are unreliable (green beans
filed under pantry, cornstarch under produce). On the real library
(74 recipes, 2026-12-03) this finds 14 protein-only mains and 9 vegetable
dishes.

The pairing is a preference applied after the main is chosen, never a gate:
a main with no side that fits the evening is planned alone.
"""

from __future__ import annotations

import re

from .models import Cuisine, Protein, Recipe

#: Proteins light enough that a dish built on them is still a vegetable dish:
#: tomato and egg, tofu and broccoli, corn and black beans.
LIGHT_PROTEINS = frozenset({Protein.NONE, Protein.EGG, Protein.LEGUME, Protein.TOFU})

#: Vegetables, as whole words anywhere in an ingredient name ("butternut
#: squash, cubed", "baby spinach"). Aromatics, herbs, citrus and potatoes are
#: left out on purpose: garlic and scallions do not make a dish green, and a
#: potato is the starch.
VEGETABLES = (
    "broccoli", "broccolini", "cauliflower", "cabbage", "bok choy", "gai lan",
    "choy sum", "carrot", "celery", "bell pepper", "poblano", "tomato",
    "cucumber", "zucchini", "squash", "eggplant", "mushroom", "shiitake",
    "cremini", "spinach", "kale", "chard", "lettuce", "little gem", "romaine",
    "arugula", "greens", "collard", "radish", "green bean", "long bean",
    "snap pea", "snow pea", "pea", "corn", "asparagus", "brussels sprout",
    "leek", "fennel", "okra", "artichoke", "beet", "edamame", "watercress",
    "endive", "radicchio", "kohlrabi", "turnip", "parsnip", "vegetable",
    "bean sprout", "sweet potato",
)

#: Names that contain a vegetable word without being a vegetable.
_FALSE_FRIENDS = (
    "tomato paste", "tomato sauce", "vegetable oil", "vegetable or", "vegetable broth",
    "vegetable stock", "corn tortilla", "corn chip", "cornstarch", "corn starch",
    "dried shiitake", "mushroom sauce", "mushroom soy",
)

_VEGETABLE = re.compile(
    r"\b(" + "|".join(re.escape(v) for v in sorted(VEGETABLES, key=len, reverse=True)) + r")(?:e?s)?\b"
)

#: A title built on one of these is a starch or a meal, not a side, however
#: much spinach is in it.
_NOT_A_SIDE_TITLE = re.compile(
    r"\b(pasta|noodles?|rice|gnocchi|ramen|orzo|tortellini|mian|soup|chili|curry)\b"
)

#: Tags that rule a recipe out as a dinner side.
_NOT_DINNER = frozenset({"breakfast", "dessert", "snack"})


#: Cuisines that sit together on one table. A Mexican corn salad beside
#: Sichuan noodles is two dinners, not one.
_FAMILIES = (
    frozenset({Cuisine.CHINESE, Cuisine.JAPANESE, Cuisine.KOREAN, Cuisine.THAI,
               Cuisine.VIETNAMESE, Cuisine.ASIAN_OTHER}),
    frozenset({Cuisine.INDIAN}),
    frozenset({Cuisine.MEDITERRANEAN, Cuisine.ITALIAN, Cuisine.AMERICAN}),
    frozenset({Cuisine.MEXICAN, Cuisine.AMERICAN}),
)


def cuisines_go_together(a: Cuisine, b: Cuisine) -> bool:
    """Whether a side of cuisine `b` belongs beside a main of cuisine `a`.

    "Other" passes: it means unknown, not foreign - most of the library is
    "other" until cuisine guessing improves, and refusing those would leave
    most mains without a side.
    """
    if Cuisine.OTHER in (a, b) or a is b:
        return True
    return any(a in family and b in family for family in _FAMILIES)


def vegetables(recipe: Recipe) -> list[str]:
    """The recipe's ingredient lines that are vegetables."""
    found = []
    for ingredient in recipe.ingredients:
        name = ingredient.name.lower()
        for phrase in _FALSE_FRIENDS:
            name = name.replace(phrase, " ")
        if _VEGETABLE.search(name):
            found.append(ingredient.name)
    return found


def _heavy_protein(recipe: Recipe) -> bool:
    return any(p not in LIGHT_PROTEINS for p in recipe.proteins)


def needs_vegetable_side(recipe: Recipe) -> bool:
    """A main that is protein and seasoning, with no vegetable in it or beside it."""
    if "complete_meal" in recipe.tags or not _heavy_protein(recipe):
        return False
    if vegetables(recipe):
        return False
    served = " ".join(recipe.serve_with).lower()
    return not (served and _VEGETABLE.search(served))


def is_vegetable_side(recipe: Recipe) -> bool:
    """A dish built on vegetables, with at most a light protein.

    Tagged `side_dish` counts whenever it has a vegetable. Otherwise it needs
    two vegetables, or one the title is named after ("Brussels Sprout Salad",
    "Chinese Tomato Egg Stir-fry"), and a title that is not a starch or a meal.
    """
    if _NOT_DINNER.intersection(recipe.tags):
        return False
    veg = vegetables(recipe)
    if not veg:
        return False
    if "side_dish" in recipe.tags:
        return True
    if _heavy_protein(recipe) or _NOT_A_SIDE_TITLE.search(recipe.title.lower()):
        return False
    title = recipe.title.lower()
    return len(veg) >= 2 or "salad" in title or bool(_VEGETABLE.search(title))
