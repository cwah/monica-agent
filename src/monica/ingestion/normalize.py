"""Ingredient line parsing.

Turns "1 1/2 pounds chicken thighs and drumsticks" into a structured
`Ingredient`. Deterministic and regex-driven, because it runs on every line of
every recipe and an LLM call per line would be slow, costly and non-reproducible.

The LLM fallback in `web.py` handles whole recipes the scrapers cannot read at
all - not individual lines this function fumbles. When this function is unsure it
returns an unmeasured quantity and keeps `raw_text` intact, which degrades to "a
reminder on the shopping list" rather than a wrong number.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from ..models import GroceryCategory, Ingredient, Quantity, Unit

#: Written and unicode fractions seen in recipe text.
_FRACTIONS = {
    "\N{VULGAR FRACTION ONE HALF}": Decimal("0.5"),
    "\N{VULGAR FRACTION ONE THIRD}": Decimal("0.333"),
    "\N{VULGAR FRACTION TWO THIRDS}": Decimal("0.667"),
    "\N{VULGAR FRACTION ONE QUARTER}": Decimal("0.25"),
    "\N{VULGAR FRACTION THREE QUARTERS}": Decimal("0.75"),
    "\N{VULGAR FRACTION ONE EIGHTH}": Decimal("0.125"),
}

_UNIT_WORDS: dict[str, Unit] = {
    "gram": Unit.GRAM, "grams": Unit.GRAM, "g": Unit.GRAM,
    "kilogram": Unit.KILOGRAM, "kg": Unit.KILOGRAM,
    "ounce": Unit.OUNCE, "ounces": Unit.OUNCE, "oz": Unit.OUNCE,
    "pound": Unit.POUND, "pounds": Unit.POUND, "lb": Unit.POUND, "lbs": Unit.POUND,
    "milliliter": Unit.MILLILITER, "ml": Unit.MILLILITER,
    "liter": Unit.LITER, "l": Unit.LITER,
    "teaspoon": Unit.TEASPOON, "teaspoons": Unit.TEASPOON, "tsp": Unit.TEASPOON,
    "tablespoon": Unit.TABLESPOON, "tablespoons": Unit.TABLESPOON,
    "tbsp": Unit.TABLESPOON, "T": Unit.TABLESPOON,
    "cup": Unit.CUP, "cups": Unit.CUP,
    "pint": Unit.PINT, "pints": Unit.PINT,
    "quart": Unit.QUART, "quarts": Unit.QUART,
    "clove": Unit.CLOVE, "cloves": Unit.CLOVE,
    "head": Unit.HEAD, "heads": Unit.HEAD,
    "bunch": Unit.BUNCH, "bunches": Unit.BUNCH,
    "can": Unit.CAN, "cans": Unit.CAN,
    "package": Unit.PACKAGE, "packages": Unit.PACKAGE, "pkg": Unit.PACKAGE,
    "bag": Unit.BAG, "bags": Unit.BAG,
}

#: Checked in order; first match wins. Matching is word-boundary aware, so
#: "peas" does not swallow "chickpeas" and "pepper" does not swallow "black
#: pepper". Shelf-stable staples are checked first for exactly that reason.
_CATEGORY_HINTS: list[tuple[GroceryCategory, tuple[str, ...]]] = [
    (GroceryCategory.PANTRY, (
        "salt", "black pepper", "crushed red pepper", "peppercorn", "chickpea",
        "canned", "soy sauce", "fish sauce", "vinegar", "miso", "sesame oil",
        "olive oil", "neutral oil", "brown sugar", "maple syrup", "honey",
        "curry roux", "pesto", "capers", "mustard", "mayonnaise", "rice",
        "noodle", "dangmyeon", "cashew", "tortilla chips", "granola",
    )),
    (GroceryCategory.SEAFOOD, ("salmon", "shrimp", "trout", "cod", "tuna", "scallop", "crab")),
    (GroceryCategory.PREPARED, ("rotisserie",)),
    (GroceryCategory.MEAT, (
        "chicken", "beef", "pork", "sausage", "steak", "bacon", "turkey", "lamb",
    )),
    (GroceryCategory.DAIRY_ALTERNATIVE, (
        "almond yogurt", "oat milk", "vegan", "coconut yogurt", "plant butter",
        "earth balance",
    )),
    (GroceryCategory.DAIRY, ("milk", "yogurt", "butter", "cheese", "cream", "parmesan", "egg")),
    (GroceryCategory.FROZEN, ("frozen", "waffle")),
    (GroceryCategory.BAKERY, ("bread", "bagel", "pita", "tortilla", "bun")),
    (GroceryCategory.PRODUCE, (
        "onion", "garlic", "ginger", "carrot", "potato", "spinach", "kale", "lettuce",
        "tomato", "bell pepper", "zucchini", "squash", "broccoli", "cabbage", "cucumber",
        "lemon", "lime", "herb", "cilantro", "basil", "mint", "dill", "scallion",
        "mushroom", "avocado", "apple", "pear", "peach", "corn", "peas", "radish",
        "leek", "arugula", "celery", "berries", "chile", "coleslaw", "banana", "grape",
    )),
]


#: Leading noise: "2 (15-ounce) cans" -> we want the 2 and the "cans".
_PAREN = re.compile(r"\([^)]*\)")
_RANGE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:to|-|\N{EN DASH})\s*(\d+(?:\.\d+)?)")


def _parse_amount(text: str) -> tuple[Decimal | None, str]:
    """Read a leading amount.

    Patterns are tried most-specific first, because "3/4" must not be read as the
    whole number 3 with a stray "/4" left behind, and "1 1/2" must not be read as
    1. Ranges take the upper bound - buying short is worse than buying over.
    """
    # 1. range: "4 to 5", "2-3"
    if match := _RANGE.match(text):
        return Decimal(match.group(2)), text[match.end():]

    # 2. mixed number: "1 1/2"
    if match := re.match(r"^\s*(\d+)\s+(\d+)\s*/\s*(\d+)\s*", text):
        whole, num, den = match.groups()
        if Decimal(den) != 0:
            return Decimal(whole) + Decimal(num) / Decimal(den), text[match.end():]

    # 3. mixed number with a unicode fraction: "1 1/2"
    if match := re.match(rf"^\s*(\d+)\s*([{''.join(_FRACTIONS)}])\s*", text):
        return Decimal(match.group(1)) + _FRACTIONS[match.group(2)], text[match.end():]

    # 4. bare fraction: "3/4"
    if match := re.match(r"^\s*(\d+)\s*/\s*(\d+)\s*", text):
        num, den = match.groups()
        if Decimal(den) != 0:
            return Decimal(num) / Decimal(den), text[match.end():]

    # 5. bare unicode fraction
    if match := re.match(rf"^\s*([{''.join(_FRACTIONS)}])\s*", text):
        return _FRACTIONS[match.group(1)], text[match.end():]

    # 6. decimal, then plain integer
    if match := re.match(r"^\s*(\d+\.\d+)\s*", text):
        return Decimal(match.group(1)), text[match.end():]

    if match := re.match(r"^\s*(\d+)\s*", text):
        return Decimal(match.group(1)), text[match.end():]

    return None, text


def _parse_unit(text: str) -> tuple[Unit | None, str]:
    match = re.match(r"^\s*([A-Za-z]+)\.?\s+", text)
    if not match:
        return None, text
    word = match.group(1)
    unit = _UNIT_WORDS.get(word) or _UNIT_WORDS.get(word.lower())
    return (unit, text[match.end():]) if unit else (None, text)


def categorize(name: str) -> GroceryCategory:
    """First matching hint wins. Word-boundary matching avoids substring traps."""
    lowered = name.lower()
    for category, hints in _CATEGORY_HINTS:
        for hint in hints:
            if re.search(rf"\b{re.escape(hint)}", lowered):
                return category
    return GroceryCategory.PANTRY


def _clean_name(text: str) -> tuple[str, str | None]:
    """Split "shiitake mushrooms, stemmed and sliced" into name and preparation."""
    body = _PAREN.sub("", text).strip(" ,")
    preparation = None
    if "," in body:
        body, _, rest = body.partition(",")
        preparation = rest.strip() or None
    body = re.sub(r"^(of|the)\s+", "", body.strip(), flags=re.I)
    return body.strip(" ,."), preparation


def parse_ingredient_line(line: str) -> Ingredient:
    """Parse one raw ingredient line. Never raises."""
    raw = line.strip()
    working = _PAREN.sub(" ", raw)

    amount, working = _parse_amount(working)
    unit, working = _parse_unit(working)

    name, preparation = _clean_name(working)
    if not name:
        name = raw

    if amount is None:
        quantity = Quantity.unspecified()
    else:
        quantity = Quantity.of(amount, unit or Unit.COUNT)

    return Ingredient(
        raw_text=raw,
        name=name.lower(),
        quantity=quantity,
        preparation=preparation,
        category=categorize(name),
    )
