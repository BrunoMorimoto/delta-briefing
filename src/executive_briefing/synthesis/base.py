"""LLM provider protocol, error types, and strict JSON parsing helpers."""

from __future__ import annotations

import json
import re
from typing import Any, Protocol

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


class SynthesisError(RuntimeError):
    """Raised when an LLM provider fails or returns invalid structured output."""


class LLMProvider(Protocol):
    """Protocol implemented by all LLM synthesis backends."""

    def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """Generate a JSON object given system instructions and a user payload."""
        ...


def parse_json_response(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from raw LLM output, stripping optional Markdown fences."""
    cleaned = raw_text.strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise SynthesisError(f"LLM returned invalid JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise SynthesisError("LLM JSON response must be a top-level object.")

    return parsed
