"""Thin indirection so ingestion can reach Notion without importing it eagerly.

Ingestion is useful without Notion configured - parsing a PDF to look at it is a
reasonable thing to do offline - so the dependency is resolved at call time.
"""

from __future__ import annotations

from ..config import settings


def recipe_repository(client):
    from ..integrations.notion.repository import NotionRecipeRepository

    return NotionRecipeRepository(client, settings.notion_recipes_db)
