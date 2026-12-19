"""``type = "mistral"``: OpenAI-compatible, with Mistral's ``/models``, thinking chunks and replay."""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from moka_code.harness.endpoint import Chunk, ModelInfo
from moka_code.harness.providers.openai_compatible import (
    OpenAICompatible,
    _extract_reasoning,
    _tool_call_pieces,
    weakest_first,
)


def _split_content(content: Any) -> tuple[str, str]:
    """Split Mistral's ``delta.content`` (a string or structured content chunks)
    into ``(text, reasoning)``."""
    if isinstance(content, str):
        return content, ""
    if not isinstance(content, list):
        return "", ""
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            piece = block.get("text")
            if isinstance(piece, str):
                text_parts.append(piece)
        elif kind == "thinking":
            thinking = block.get("thinking")
            if isinstance(thinking, str):
                thinking_parts.append(thinking)
            elif isinstance(thinking, list):
                for inner in thinking:
                    if isinstance(inner, dict) and isinstance(inner.get("text"), str):
                        thinking_parts.append(inner["text"])
    return "".join(text_parts), "".join(thinking_parts)


class Mistral(OpenAICompatible):
    """Mistral AI (https://docs.mistral.ai).

    Mistral's ``/v1/chat/completions`` enforces strict schema validation
    (rejecting ``reasoning_content`` on replayed assistant messages with 422),
    streams reasoning inside structured ``delta.content`` ``thinking`` chunks,
    and reports ``max_context_length``, ``capabilities`` and ``reasoning_efforts``
    on ``GET /v1/models``.
    """

    type = "mistral"
    fixed_url = "https://api.mistral.ai/v1"
    label = "Mistral"
    template = """\
# [servers.mistral]
# api_key = "$MISTRAL_API_KEY"
"""

    async def list_models(self) -> list[ModelInfo]:
        """``GET /models``: chat-capable models with ``max_context_length``,
        ``capabilities.vision`` and ``reasoning_efforts``."""
        response = await asyncio.wait_for(self.client.get("/models"), timeout=self.timeout)
        response.raise_for_status()
        models = []
        for entry in response.json().get("data", []) or []:
            caps = entry.get("capabilities")
            if isinstance(caps, dict) and caps.get("completion_chat") is False:
                continue
            vision = caps.get("vision") if isinstance(caps, dict) else None
            levels = entry.get("reasoning_efforts")
            models.append(ModelInfo(
                id=entry.get("id"),
                context_window=entry.get("max_context_length"),
                images=vision if isinstance(vision, bool) else None,
                efforts=weakest_first(levels) if isinstance(levels, list)
                and all(isinstance(level, str) for level in levels) else [],
                owned_by=entry.get("owned_by"),
                raw=entry,
            ))
        return models

    def _chunk(self, data: Dict[str, Any]) -> Chunk:
        """One streamed object, unpacking Mistral's structured thinking chunks."""
        choices = data.get("choices") or []
        choice = choices[0] if choices else {}
        delta = choice.get("delta") or {}
        text, reasoning = _split_content(delta.get("content"))
        if not reasoning:
            reasoning = _extract_reasoning(delta) or ""
        return Chunk(
            text=text,
            reasoning=reasoning,
            tool_calls=_tool_call_pieces(delta.get("tool_calls")),
            usage=self._usage(data),
            finish=choice.get("finish_reason"),
        )

    def replay(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Send stored reasoning back as a Mistral ``thinking`` content block
        (never ``reasoning_content``, which Mistral rejects with HTTP 422)."""
        reasoning = entry.get("reasoning")
        if not reasoning:
            return {}
        blocks: list[Dict[str, Any]] = [
            {"type": "thinking", "thinking": [{"type": "text", "text": reasoning}]}
        ]
        content = entry.get("content")
        if isinstance(content, str) and content:
            blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            blocks.extend(content)
        return {"content": blocks}
