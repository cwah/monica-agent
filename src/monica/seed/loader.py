"""Load the YAML seed into validated Pydantic models.

The seed files are the bridge from the original markdown notes to the typed
system. They are also the fixture the demo and tests run against, which keeps
them honest - if the seed drifts out of schema, the demo fails.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import yaml

from ..models import (
    DietaryRule,
    HouseholdProfile,
    Ingredient,
    PantryItem,
    PantrySnapshot,
    Quantity,
    Recipe,
    StapleRule,
    Unit,
)
from ..models.recipe import HouseholdModification

SAMPLE_DIR = Path(__file__).resolve().parents[3] / "seed"
#: The real household's files, gitignored. When present they are what the demo,
#: the health check and the runner read; the committed files beside them are an
#: invented sample, and the only thing the tests ever see.
PRIVATE_DIR = SAMPLE_DIR / "private"
SEED_DIR = PRIVATE_DIR if PRIVATE_DIR.is_dir() else SAMPLE_DIR


def _quantity(raw: dict[str, Any] | None) -> Quantity:
    """Accept both `{amount, unit}` and flat `amount`/`unit` keys."""
    if not raw:
        return Quantity.unspecified()
    amount = raw.get("amount")
    unit = raw.get("unit", "count")
    if amount is None:
        return Quantity.unspecified()
    return Quantity.of(amount, Unit(unit))


def _ingredient(raw: dict[str, Any]) -> Ingredient:
    return Ingredient(
        raw_text=raw["raw"],
        name=raw["name"],
        quantity=_quantity(raw),
        category=raw.get("category", "pantry"),
        preparation=raw.get("preparation"),
        optional=raw.get("optional", False),
        assumed_staple=raw.get("assumed_staple", False),
        substitutes_for=raw.get("substitutes_for"),
    )


def _modification(raw: dict[str, Any]) -> HouseholdModification:
    return HouseholdModification(
        note=raw["note"].strip(),
        recorded_at=raw.get("recorded_at"),
        source=raw.get("source", "manual"),
        add_ingredients=[_ingredient(i) for i in raw.get("add_ingredients", [])],
        remove_ingredients=raw.get("remove_ingredients", []),
        replace_ingredients={
            k: _ingredient(v) for k, v in (raw.get("replace_ingredients") or {}).items()
        },
        override_servings=raw.get("override_servings"),
        extra_instructions=raw.get("extra_instructions", []),
    )


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Overlay wins, recursing into nested mappings. Lists replace, they don't append."""
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_household(path: Path | None = None) -> HouseholdProfile:
    """Load the household profile, applying `local.yaml` if it exists.

    The local file is gitignored and holds anything that should not be in version
    control - the street address, and later any machine-specific overrides. It is
    optional: the tracked seed alone produces a valid profile.
    """
    data = yaml.safe_load((path or SEED_DIR / "household.yaml").read_text())

    local = SEED_DIR / "local.yaml"
    if path is None and local.exists():
        overlay = yaml.safe_load(local.read_text()) or {}
        data = _deep_merge(data, overlay)

    data["dietary_rules"] = [DietaryRule(**r) for r in data.get("dietary_rules", [])]
    return HouseholdProfile(**data)


def load_recipes(path: Path | None = None) -> list[Recipe]:
    data = yaml.safe_load((path or SEED_DIR / "recipes.yaml").read_text())
    recipes: list[Recipe] = []
    for raw in data["recipes"]:
        raw = dict(raw)
        raw["ingredients"] = [_ingredient(i) for i in raw.get("ingredients", [])]
        raw["modifications"] = [_modification(m) for m in raw.get("modifications", [])]
        raw["serve_with"] = raw.get("serve_with", [])
        recipes.append(Recipe(**raw))
    return recipes


def load_pantry(on: date, path: Path | None = None) -> PantrySnapshot:
    data = yaml.safe_load((path or SEED_DIR / "pantry.yaml").read_text())

    items = []
    for raw in data.get("items", []):
        raw = dict(raw)
        quantity = _quantity(raw.pop("quantity", None))
        raw.pop("notes", None)
        items.append(PantryItem(quantity=quantity, **raw))

    staples = []
    for raw in data.get("staples", []):
        raw = dict(raw)
        qty = raw.pop("quantity_per_purchase", None)
        staples.append(
            StapleRule(
                quantity_per_purchase=_quantity(qty) if qty else Quantity.of(1, Unit.COUNT),
                **raw,
            )
        )

    return PantrySnapshot(captured_at=on, items=items, staples=staples)
