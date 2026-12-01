"""Message rendering. Kept apart from handlers so it is unit-testable."""

from __future__ import annotations

from ...models import Concern, GroceryList, MealPlan, Recipe


def render_plan(plan: MealPlan, recipes: dict[str, Recipe]) -> str:
    lines = [f"*Week of {plan.week_start:%b %-d}*", ""]
    for meal in plan.meals:
        title = recipes[meal.recipe_id].title if meal.recipe_id in recipes else meal.note
        marker = {"cook": "\N{FIRE}", "leftover": "\N{CLOCKWISE OPEN CIRCLE ARROW}", "flex": "\N{FORK AND KNIFE}"}[
            meal.kind.value
        ]
        suffix = ""
        recipe = recipes.get(meal.recipe_id) if meal.recipe_id else None
        if recipe and recipe.serve_with:
            suffix = f"  _(with {', '.join(recipe.serve_with)})_"
        lines.append(f"{marker} {meal.day:%a %-d} - {title or '-'}{suffix}")

    if plan.rationale:
        lines += ["", f"_{plan.rationale}_"]

    advisories = [v for v in plan.violations if not v.blocking]
    if advisories:
        lines += ["", "*Worth knowing*"]
        lines += [f"\N{WARNING SIGN} {v.message}" for v in advisories]

    blocking = plan.blocking_violations
    if blocking:
        lines += ["", "*Unresolved problems*"]
        lines += [f"\N{CROSS MARK} {v.message}" for v in blocking]

    return "\n".join(lines)


def render_attention(concerns: list[Concern], grocery: GroceryList | None) -> str:
    """What to look at before approving - first in the message, or nothing.

    Approving should be one tap when nothing is in doubt, and when something
    is, it should not take opening the full list to find out what.
    """
    lines: list[str] = []
    if concerns:
        lines.append("*Before you approve*")
        for c in concerns:
            lines.append(f"\N{WARNING SIGN} {c.message}")
            if c.ask:
                lines.append(f"    _{c.ask}_")
    review = grocery.review_needed if grocery else []
    if review:
        if lines:
            lines.append("")
        lines.append(f"*Check on the list* ({len(review)})")
        lines += [
            f"  \N{BULLET} {line.name}" + (f" - {line.note}" if line.note else "")
            for line in review
        ]
    return "\n".join(lines)


def render_grocery(grocery: GroceryList) -> str:
    lines = [f"*Shopping - week of {grocery.week_start:%b %-d}*"]
    for order in grocery.orders:
        lines += [
            "",
            (
                f"*Order {order.index + 1}* - place {order.place_on:%a %b %-d}, "
                f"covers {order.covers_start:%b %-d}-{order.covers_end:%b %-d}"
            ),
        ]
        for category, items in order.by_category().items():
            ordinary = [i for i in items if not i.specialty]
            if not ordinary:
                continue
            lines.append(f"_{category.value}_")
            lines += [f"  \N{BULLET} {line.render()}" for line in ordinary]

    if grocery.specialty:
        lines += ["", "*Stock up* - not Whole Foods; keeps for months"]
        lines += [f"  \N{BULLET} {line.render()}" for line in grocery.specialty]

    if grocery.review_needed:
        lines += ["", "*Check these*"]
        lines += [
            f"  \N{WARNING SIGN} {line.name}" + (f" - {line.note}" if line.note else "")
            for line in grocery.review_needed
        ]

    if grocery.excluded:
        lines += ["", f"_Omitted: {len(grocery.excluded)} items (pantry stock, staples, never-order)_"]

    return "\n".join(lines)


def render_ingestion(result) -> str:
    recipe = result.recipe
    lines = [
        f"*{recipe.title}*",
        f"via {result.method}"
        + (" \N{WARNING SIGN} needs review" if result.needs_review else ""),
        "",
        f"Serves {recipe.servings} | {recipe.total_minutes or '?'} min | {recipe.vessel.value}",
        "",
        "*Ingredients*",
    ]
    lines += [f"  \N{BULLET} {i.raw_text}" for i in recipe.ingredients[:25]]
    if len(recipe.ingredients) > 25:
        lines.append(f"  ... and {len(recipe.ingredients) - 25} more")
    if result.warnings:
        lines += ["", *[f"\N{WARNING SIGN} {w}" for w in result.warnings]]
    return "\n".join(lines)
