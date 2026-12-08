"""Recipes and the household-modification layer.

Design rule: **the base recipe is immutable and never edited.** Household tweaks
live in a separate `HouseholdModification` list, mirroring the dedicated callout
block on the Notion page. That separation matters for two reasons:

1. Re-ingesting a recipe from its source URL must never clobber your notes.
2. The LLM prompt context can present base and tweaks distinctly, so the model
   knows "the recipe says frozen spinach, but this household uses fresh" rather
   than seeing a single blended blob.

`Recipe.resolved()` applies the modifications and returns a `ResolvedRecipe`,
which is what the grocery calculator actually consumes.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .enums import (
    Cuisine,
    GroceryCategory,
    Protein,
    ReheatQuality,
    Season,
    SourceType,
    Vessel,
)
from .quantity import Quantity
from .types import UrlStr


class Ingredient(BaseModel):
    """One line of a recipe's ingredient list.

    `raw_text` is preserved verbatim so a human can always audit what the parser
    did to it.
    """

    raw_text: str
    name: str = Field(description="Normalized, e.g. 'shiitake mushrooms'")
    quantity: Quantity = Field(default_factory=Quantity.unspecified)
    preparation: str | None = Field(default=None, description="'thinly sliced', 'stemmed'")
    category: GroceryCategory = GroceryCategory.PANTRY
    optional: bool = False

    #: Set when this line is a household substitution for something else,
    #: e.g. plant butter standing in for dairy butter.
    substitutes_for: str | None = None

    #: Pantry staples we assume are on hand and omit from the list unless empty.
    assumed_staple: bool = False

    def scaled(self, factor: Decimal | float) -> Ingredient:
        return self.model_copy(update={"quantity": self.quantity.scaled(factor)})

    @property
    def key(self) -> str:
        """Aggregation key. Lowercased name; the normalizer is responsible for
        making 'Organic Lemon' and 'lemons' agree before we get here."""
        return self.name.strip().lower()


class HouseholdModification(BaseModel):
    """A tweak this household applies, recorded separately from the base recipe."""

    note: str = Field(description="Verbatim text as written by the household")
    recorded_at: date | None = None
    source: Literal["notion", "nyt_private_note", "telegram", "manual"] = "manual"

    add_ingredients: list[Ingredient] = Field(default_factory=list)
    remove_ingredients: list[str] = Field(
        default_factory=list, description="Ingredient keys to drop"
    )
    replace_ingredients: dict[str, Ingredient] = Field(
        default_factory=dict, description="key -> replacement line"
    )

    override_servings: int | None = None
    override_active_minutes: int | None = None
    extra_instructions: list[str] = Field(default_factory=list)

    @property
    def is_structural(self) -> bool:
        """True when the tweak changes the shopping list, not just technique."""
        return bool(
            self.add_ingredients
            or self.remove_ingredients
            or self.replace_ingredients
            or self.override_servings
        )


class SourceRating(BaseModel):
    """Published rating on the source site, for the quality floor.

    The household rule is >= 4.5 stars with 100+ reviews, but it applies only to
    recipes the *agent* proposes. Anything already in the recipe box is
    pre-vetted by a human and exempt - see `Recipe.meets_quality_floor`.
    """

    stars: Decimal | None = None
    review_count: int | None = None
    checked_on: date | None = None


class RecipeSummary(BaseModel):
    """What a recipe is called and where it came from - no ingredients.

    Reading the full library from Notion is one request per page (half a
    minute for 70 recipes); this is one query. Enough to find a recipe by
    name or spot a duplicate.
    """

    id: str
    title: str
    source_url: str | None = None
    #: Whether the page has a gallery cover - the dish photo reminder only
    #: asks about recipes that have none.
    has_cover: bool = False


class Recipe(BaseModel):
    id: str
    title: str
    source_type: SourceType = SourceType.WEB
    source_url: UrlStr | None = None
    author: str | None = None

    servings: int = Field(gt=0, description="As written by the source")
    #: Hands-on time. Recipe sites do not publish this - NYT's "Prep Time" is
    #: pre-cooking chopping, which is not the same thing and reads absurdly low
    #: (5 minutes for a dish that occupies half an hour). So this is left empty
    #: on import and only set by a human, where it carries real information: a
    #: 90-minute braise that is 10 minutes of work is a fine weeknight dish.
    active_minutes: int | None = None
    #: Elapsed time start to finish. Always populated from the source, and the
    #: default scheduling signal because it is what ties you to the kitchen.
    total_minutes: int | None = None
    vessel: Vessel = Vessel.MULTI

    proteins: list[Protein] = Field(default_factory=list)
    cuisine: Cuisine = Cuisine.OTHER
    seasons: list[Season] = Field(default_factory=lambda: [Season.YEAR_ROUND])

    ingredients: list[Ingredient] = Field(default_factory=list)
    instructions: list[str] = Field(default_factory=list)

    source_rating: SourceRating = Field(default_factory=SourceRating)
    #: Whether a human has personally vetted this recipe (in the box / cooked it).
    user_vetted: bool = False
    user_rating: int | None = Field(default=None, ge=1, le=5)
    times_cooked: int = 0

    reheat_quality: ReheatQuality = ReheatQuality.ACCEPTABLE
    baby_notes: str | None = Field(
        default=None, description="What the infant can eat, and when to pull their portion"
    )

    #: Accompaniments that turn this into a dinner. A dish can be a perfectly
    #: good main and still need a carb alongside - a chicken salad with bread is
    #: dinner; the same salad alone is lunch. Listing it here makes the dish a
    #: complete meal for planning, puts the accompaniment on the shopping list,
    #: and prints it on the plan so it is not forgotten at the table.
    serve_with: list[str] = Field(default_factory=list)

    modifications: list[HouseholdModification] = Field(default_factory=list)

    notion_page_id: str | None = None
    cover_image_url: UrlStr | None = None
    tags: list[str] = Field(default_factory=list)

    @property
    def effort_minutes(self) -> int:
        """What this costs you on a weeknight.

        A human-recorded hands-on time wins when present, because it is the
        better answer and someone deliberately supplied it. Otherwise elapsed
        time, which overstates the burden for a slow braise but never pretends
        a 30-minute dish takes 5.
        """
        if self.active_minutes is not None:
            return self.active_minutes
        return self.total_minutes if self.total_minutes is not None else 999

    @field_validator("proteins")
    @classmethod
    def _at_least_none(cls, v: list[Protein]) -> list[Protein]:
        return v or [Protein.NONE]

    # -- quality floor ---------------------------------------------------

    def meets_quality_floor(self, min_stars: Decimal, min_reviews: int) -> bool:
        """User-supplied recipes bypass the floor; agent proposals must clear it."""
        if self.user_vetted:
            return True
        r = self.source_rating
        if r.stars is None or r.review_count is None:
            return False
        return r.stars >= min_stars and r.review_count >= min_reviews

    # -- resolution ------------------------------------------------------

    @property
    def effective_servings(self) -> int:
        for mod in reversed(self.modifications):
            if mod.override_servings:
                return mod.override_servings
        return self.servings

    def refreshed_from(self, source: Recipe) -> Recipe:
        """This recipe with what the source owns re-read from `source`.

        A re-import fixes what parsing got wrong - the ingredient lines, the
        servings, the times - and must not undo what the household has set
        since: the title, cuisine, proteins, tags, hands-on time, rating, Times
        Cooked, notes. So only `SOURCE_FIELDS` are taken from the new parse,
        and only where it found something: a PDF of a page saved by link has no
        link and no star rating, and dropping the stars would put the recipe
        under the quality floor.
        """
        update = {}
        for field in SOURCE_FIELDS:
            value = getattr(source, field)
            if value in (None, []) or value == SourceRating():
                continue
            update[field] = value
        if "source_url" not in update:
            update.pop("source_type", None)  # a photo of a web recipe is still a web recipe
        return self.model_copy(update=update)

    def resolved(self, scale: Decimal | float = 1) -> ResolvedRecipe:
        """Apply modifications in order, then scale.

        Order matters: replacements and removals act on the base list, additions
        append, and only then does the batch multiplier apply to everything.
        """
        lines: dict[str, Ingredient] = {i.key: i for i in self.ingredients}

        for mod in self.modifications:
            for key in mod.remove_ingredients:
                lines.pop(key.strip().lower(), None)
            for key, replacement in mod.replace_ingredients.items():
                lines.pop(key.strip().lower(), None)
                lines[replacement.key] = replacement
            for added in mod.add_ingredients:
                if added.key in lines:
                    existing = lines[added.key]
                    if existing.quantity.can_add(added.quantity):
                        lines[added.key] = existing.model_copy(
                            update={"quantity": existing.quantity + added.quantity}
                        )
                        continue
                lines[added.key] = added

        factor = Decimal(str(scale))
        return ResolvedRecipe(
            recipe_id=self.id,
            title=self.title,
            scale=factor,
            servings=int(self.effective_servings * factor),
            ingredients=[line.scaled(factor) for line in lines.values()],
            instructions=self.instructions
            + [step for mod in self.modifications for step in mod.extra_instructions],
        )

    # -- LLM context -----------------------------------------------------

    def prompt_context(self) -> str:
        """Render for an LLM with base and household layers kept distinct."""
        parts = [
            f"# {self.title}",
            f"Source: {self.source_url or 'manual entry'}",
            (
                f"Yields {self.servings} | {self.active_minutes or '?'} min active "
                f"| {self.vessel.value} | {self.cuisine.value}"
            ),
            f"Reheats: {self.reheat_quality.value}",
            "",
            "## Base ingredients (as published - do not alter)",
        ]
        parts += [f"- {i.raw_text}" for i in self.ingredients]

        if self.modifications:
            parts += ["", "## Household modifications (authoritative - these override the base)"]
            for mod in self.modifications:
                stamp = f" ({mod.recorded_at})" if mod.recorded_at else ""
                parts.append(f"- {mod.note}{stamp}")

        if self.serve_with:
            parts += ["", f"Serve with: {', '.join(self.serve_with)}"]
        if self.baby_notes:
            parts += ["", f"## Infant portion\n{self.baby_notes}"]
        return "\n".join(parts)


class ResolvedRecipe(BaseModel):
    """A recipe with modifications applied and batch scaling baked in.

    This is the only thing the grocery calculator should ever see - it cannot
    accidentally read a base ingredient the household has replaced.
    """

    recipe_id: str
    title: str
    scale: Decimal
    servings: int
    ingredients: list[Ingredient]
    instructions: list[str] = Field(default_factory=list)


#: What a re-import takes from the source; everything else on a saved recipe
#: is the household's. Instructions are not stored in Notion, but the copy in
#: hand should still match the ingredients it came with.
SOURCE_FIELDS = (
    "source_type", "source_url", "author", "servings", "total_minutes",
    "ingredients", "instructions", "source_rating",
)
