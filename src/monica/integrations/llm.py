"""Anthropic adapter for LLMPort.

Used for three jobs, all of them extraction rather than judgement: parsing a
recipe page the scrapers cannot read, reading a PDF or photo, and writing the
plan's rationale prose. Recipe *selection* stays deterministic - see
graph/nodes/planner.py for why.
"""

from __future__ import annotations

import base64
import json
import logging

from ..config import settings

log = logging.getLogger(__name__)

MAX_TOKENS = 8000


class AnthropicLLM:
    def __init__(self, api_key: str | None = None, model: str | None = None,
                 parsing_model: str | None = None) -> None:
        import anthropic

        self._client = anthropic.Anthropic(api_key=api_key or settings.anthropic_api_key)
        self._model = model or settings.planning_model
        self._parsing_model = parsing_model or settings.parsing_model

    def complete(self, system: str, user: str, *, json_schema: dict | None = None) -> str:
        prompt = user
        if json_schema:
            prompt = (
                f"{user}\n\nReturn JSON matching this schema:\n"
                f"{json.dumps(json_schema, indent=1)}"
            )
        response = self._client.messages.create(
            model=self._parsing_model if json_schema else self._model,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(block.text for block in response.content if block.type == "text")

    def vision(self, system: str, user: str, image_bytes: bytes, media_type: str) -> str:
        """Images and PDFs both arrive here; Anthropic takes PDFs as documents."""
        encoded = base64.standard_b64encode(image_bytes).decode()
        block_type = "document" if media_type == "application/pdf" else "image"
        response = self._client.messages.create(
            model=self._parsing_model,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=[{
                "role": "user",
                "content": [
                    {"type": block_type,
                     "source": {"type": "base64", "media_type": media_type, "data": encoded}},
                    {"type": "text", "text": user},
                ],
            }],
        )
        return "".join(block.text for block in response.content if block.type == "text")
