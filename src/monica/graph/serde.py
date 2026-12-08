"""Checkpoint serialization allowlist.

LangGraph checkpoints graph state with msgpack and, by default, warns on every
custom type it deserializes - a future version will refuse them outright. Since
the approval interrupt means every run is checkpointed and resumed, our domain
models must be registered explicitly.

Passing the types themselves (rather than module/name string pairs) keeps this
list honest: a renamed class breaks the import here rather than silently
reverting to a warning at runtime.
"""

from __future__ import annotations

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from ..models import (
    BusySlot,
    CalendarEvent,
    Concern,
    CookSession,
    Cuisine,
    DayLoad,
    DietaryRule,
    Dimension,
    EditAction,
    GroceryCategory,
    GroceryEdit,
    GroceryLine,
    GroceryList,
    HouseholdModification,
    HouseholdProfile,
    InfantProfile,
    Ingredient,
    MealKind,
    MealPlan,
    OrderWindow,
    PantryDraw,
    PantryItem,
    PantrySnapshot,
    PlannedMeal,
    PlanStatus,
    Protein,
    Quantity,
    Recipe,
    ReheatQuality,
    ResolvedRecipe,
    RuleKind,
    RuleViolation,
    Season,
    Severity,
    SourceRating,
    SourceType,
    StapleRule,
    StorageLocation,
    StoreProfile,
    TripWindow,
    Unit,
    Vessel,
    WeekAvailability,
)
from .state import ApprovalDecision, SwapRequest, TraceEvent

#: Every type that can appear in PlanningState, directly or nested.
CHECKPOINT_TYPES: tuple[type, ...] = (
    # enums
    Cuisine, Dimension, EditAction, GroceryCategory, MealKind, PlanStatus, Protein,
    ReheatQuality, RuleKind, Season, Severity, SourceType, StorageLocation,
    Unit, Vessel,
    # value objects
    Quantity, Ingredient, SourceRating, HouseholdModification,
    # aggregates
    Recipe, ResolvedRecipe, PantryItem, StapleRule, PantrySnapshot,
    DietaryRule, InfantProfile, StoreProfile, HouseholdProfile,
    BusySlot, DayLoad, CookSession, PlannedMeal, RuleViolation, MealPlan,
    CalendarEvent, TripWindow, WeekAvailability, Concern,
    GroceryLine, OrderWindow, GroceryList, PantryDraw, GroceryEdit,
    # graph-local
    ApprovalDecision, SwapRequest, TraceEvent,
)


def build_serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES)


def build_memory_checkpointer():
    """In-memory checkpointer. Fine for tests and the demo, not for production -
    the approval interrupt can outlive the process."""
    from langgraph.checkpoint.memory import InMemorySaver

    return InMemorySaver(serde=build_serializer())


def build_sqlite_checkpointer(path):
    """Durable checkpointer. Use this anywhere a human has to tap a button."""
    import sqlite3

    from langgraph.checkpoint.sqlite import SqliteSaver

    conn = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(conn, serde=build_serializer())
