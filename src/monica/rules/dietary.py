"""The rule engine behind the guardrail node.

Each checker takes the plan plus the resolved recipes and yields
`RuleViolation`s. Hard violations force a replan; soft ones ride along to the
human as advisories.

Rules are *data* (`DietaryRule` on the household profile) evaluated by these
functions, rather than code per household. Adding "no shellfish" is a Notion row,
not a deploy.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import date, timedelta

from ..models import (
    DietaryRule,
    HouseholdProfile,
    MealPlan,
    Protein,
    Recipe,
    ReheatQuality,
    RuleKind,
    RuleViolation,
    Severity,
)


def _matches(rule: DietaryRule, recipe: Recipe) -> list[str]:
    """Ingredient raw-texts in `recipe` that trip `rule`."""
    hits: list[str] = []
    for ingredient in recipe.ingredients:
        haystack = f"{ingredient.key} {ingredient.raw_text.lower()}"
        if any(pattern.lower() in haystack for pattern in rule.ingredient_patterns):
            # A household substitution already neutralises the rule.
            if rule.allows_substitution and ingredient.substitutes_for:
                continue
            hits.append(ingredient.raw_text)
    return hits


def _dishes(plan: MealPlan, recipes: dict[str, Recipe]) -> Iterator[tuple[date, Recipe]]:
    """(cook day, recipe) for every dish cooked - each main and its side.

    The rules about what may be eaten apply to the side exactly as to the
    main: a "no shellfish" household does not want shrimp in the salad.
    """
    for session in plan.cook_sessions:
        for recipe_id in (session.recipe_id, session.side_recipe_id):
            recipe = recipes.get(recipe_id) if recipe_id else None
            if recipe is not None:
                yield session.day, recipe


def check_exclusions(
    plan: MealPlan, recipes: dict[str, Recipe], household: HouseholdProfile
) -> Iterator[RuleViolation]:
    """EXCLUDE rules: an ingredient that must not appear at all."""
    for rule in household.dietary_rules:
        if rule.kind is not RuleKind.EXCLUDE:
            continue
        for day, recipe in _dishes(plan, recipes):
            if rule.proteins and set(rule.proteins).intersection(recipe.proteins):
                yield RuleViolation(
                    rule_id=rule.id,
                    severity=rule.severity,
                    message=f"{recipe.title} uses excluded protein",
                    recipe_id=recipe.id,
                    day=day,
                    suggestion=rule.rationale,
                )
                continue

            hits = _matches(rule, recipe)
            if hits:
                substitutes = ", ".join(rule.accepted_substitutes) or "an approved substitute"
                yield RuleViolation(
                    rule_id=rule.id,
                    severity=Severity.SOFT if rule.allows_substitution else rule.severity,
                    message=f"{recipe.title} contains {', '.join(hits[:3])}",
                    recipe_id=recipe.id,
                    day=day,
                    suggestion=(
                        f"substitute with {substitutes}"
                        if rule.allows_substitution
                        else rule.rationale
                    ),
                )


def check_cadence(
    plan: MealPlan,
    recipes: dict[str, Recipe],
    household: HouseholdProfile,
    history: Iterable[tuple[date, str]] = (),
) -> Iterator[RuleViolation]:
    """LIMIT_CADENCE rules, e.g. coconut at most one batch per fortnight.

    `history` is (cook_date, recipe_id) for previously cooked meals, so the
    window extends backwards past this week's boundary.
    """
    recipes_by_id = recipes
    for rule in household.cadence_rules():
        if rule.max_occurrences is None or rule.window_days is None:
            continue

        window_start = plan.week_start - timedelta(days=rule.window_days)
        occurrences: list[tuple[date, str]] = []

        for when, recipe_id in history:
            if window_start <= when < plan.week_start:
                past = recipes_by_id.get(recipe_id)
                if past and _matches(rule, past):
                    occurrences.append((when, recipe_id))

        for day, recipe in _dishes(plan, recipes_by_id):
            if _matches(rule, recipe):
                occurrences.append((day, recipe.id))

        if len(occurrences) > rule.max_occurrences:
            offending = occurrences[rule.max_occurrences :]
            for when, recipe_id in offending:
                yield RuleViolation(
                    rule_id=rule.id,
                    severity=rule.severity,
                    message=(
                        f"{recipes_by_id[recipe_id].title} exceeds the limit of "
                        f"{rule.max_occurrences} per {rule.window_days} days"
                    ),
                    recipe_id=recipe_id,
                    day=when,
                    suggestion=rule.rationale,
                )


def check_protein_variety(
    plan: MealPlan, recipes: dict[str, Recipe], household: HouseholdProfile
) -> Iterator[RuleViolation]:
    """Soft: the same protein twice in one week, unless prep is genuinely shared."""
    seen: dict[Protein, list[str]] = {}
    for session in plan.cook_sessions:
        recipe = recipes.get(session.recipe_id)
        if recipe is None:
            continue
        for protein in recipe.proteins:
            if protein is Protein.NONE:
                continue
            seen.setdefault(protein, []).append(recipe.title)

    for protein, titles in seen.items():
        if len(titles) > 1:
            yield RuleViolation(
                rule_id="protein_variety",
                severity=Severity.SOFT,
                message=f"{protein.value} appears in {len(titles)}: {', '.join(titles)}",
                suggestion=(
                    "Acceptable if it saves prep (one protein cook serving several "
                    "meals); otherwise vary it."
                ),
            )


def check_leftover_viability(
    plan: MealPlan, recipes: dict[str, Recipe], household: HouseholdProfile
) -> Iterator[RuleViolation]:
    """Advisory: how well the week's dishes hold.

    This used to block a plan outright, which disqualified every fish recipe in
    the library. The household's actual preference is softer - roughly one dish
    a week that keeps well, not three - so a poorly-reheating dish is now worth
    flagging, not refusing.
    """
    keepers = 0
    for session in plan.cook_sessions:
        recipe = recipes.get(session.recipe_id)
        if recipe is None:
            continue
        if recipe.reheat_quality.suitable_for_leftovers:
            keepers += 1
        if not session.leftover_days:
            continue
        if not recipe.reheat_quality.suitable_for_leftovers:
            yield RuleViolation(
                rule_id="leftover_viability",
                severity=Severity.SOFT,
                message=f"{recipe.title} reheats {recipe.reheat_quality.value} but covers "
                f"{len(session.leftover_days)} leftover night(s)",
                recipe_id=recipe.id,
                day=session.day,
                suggestion="Eat it the night it is cooked, or plan something else for day two.",
            )
        elif recipe.reheat_quality is ReheatQuality.ACCEPTABLE:
            yield RuleViolation(
                rule_id="leftover_viability",
                severity=Severity.SOFT,
                message=f"{recipe.title} is only 'acceptable' reheated",
                recipe_id=recipe.id,
                day=session.day,
                suggestion="Store components separately to keep day two decent.",
            )

    if plan.cook_sessions and keepers == 0:
        yield RuleViolation(
            rule_id="leftover_viability",
            severity=Severity.SOFT,
            message="nothing this week keeps well - every dish wants eating fresh",
            suggestion="One dish that holds makes the week more forgiving.",
        )


def check_coverage(
    plan: MealPlan, recipes: dict[str, Recipe], household: HouseholdProfile
) -> Iterator[RuleViolation]:
    """Hard: the week must have the expected number of cooks."""
    if len(plan.cook_sessions) < household.cooks_per_week:
        yield RuleViolation(
            rule_id="coverage",
            severity=Severity.HARD,
            message=(
                f"only {len(plan.cook_sessions)} cooks planned, "
                f"{household.cooks_per_week} required"
            ),
            suggestion="Relax a filter or add recipes to the box.",
        )

    uncovered = plan.uncovered_days()
    if len(uncovered) > household.flex_nights:
        yield RuleViolation(
            rule_id="coverage",
            severity=Severity.SOFT,
            message=f"{len(uncovered)} nights uncovered, expected {household.flex_nights}",
        )


def check_effort_fits_the_day(
    plan: MealPlan, recipes: dict[str, Recipe], household: HouseholdProfile
) -> Iterator[RuleViolation]:
    """A long cook must not land on a weeknight.

    Scoring already makes this very unlikely; this catches the case where the
    eligible pool left no alternative, so the human sees it rather than
    discovering it at 7pm on a Tuesday.
    """
    for session in plan.cook_sessions:
        recipe = recipes.get(session.recipe_id)
        if recipe is None:
            continue
        # A side is cooked the same evening, so its time counts too. The
        # planner only pairs one that fits; this catches anything that slips.
        side = recipes.get(session.side_recipe_id) if session.side_recipe_id else None
        minutes = recipe.effort_minutes + (side.effort_minutes if side else 0)
        limit = household.effort_limit_for(session.day)
        if minutes > limit:
            kind = "weekend" if session.day.weekday() in (5, 6) else "weeknight"
            what = f"{recipe.title} with {side.title}" if side else recipe.title
            yield RuleViolation(
                rule_id="effort_fits_the_day",
                severity=Severity.HARD,
                message=(
                    f"{what} needs {minutes} min on "
                    f"{session.day:%A}, over the {kind} limit of {limit}"
                ),
                recipe_id=recipe.id,
                day=session.day,
                suggestion="Move it to a weekend, or pick something quicker.",
            )


ALL_CHECKS = (
    check_exclusions,
    check_cadence,
    check_protein_variety,
    check_leftover_viability,
    check_effort_fits_the_day,
    check_coverage,
)


def evaluate(
    plan: MealPlan,
    recipes: dict[str, Recipe],
    household: HouseholdProfile,
    history: Iterable[tuple[date, str]] = (),
) -> list[RuleViolation]:
    """Run every check. Order is stable so the output diffs cleanly run to run."""
    findings: list[RuleViolation] = []
    for check in ALL_CHECKS:
        if check is check_cadence:
            findings.extend(check(plan, recipes, household, history))
        else:
            findings.extend(check(plan, recipes, household))
    return findings
