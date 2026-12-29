"""LLM provider protocol, error types, and strict JSON parsing helpers."""

from __future__ import annotations

import json
import re
from typing import Any, Protocol

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


class SynthesisError(RuntimeError):
    """Raised when an LLM provider fails or returns invalid structured output."""


class LLMProvider(Protocol):
    """Protocol implemented by all LLM synthesis backends."""

    def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """Generate a JSON object given system instructions and a user payload."""
        ...


def parse_json_response(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from LLM output, recovering from fences, noise, or trailing commas."""
    cleaned = raw_text.strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as first_exc:
        decoder = json.JSONDecoder()
        parsed = None
        for candidate in (cleaned, _TRAILING_COMMA_RE.sub(r"\1", cleaned)):
            brace_idx = candidate.find("{")
            if brace_idx == -1:
                continue
            try:
                decoded, _end = decoder.raw_decode(candidate, brace_idx)
                parsed = decoded
                break
            except json.JSONDecodeError:
                continue
        if parsed is None:
            raise SynthesisError(f"LLM returned invalid JSON: {first_exc}") from first_exc

    if not isinstance(parsed, dict):
        raise SynthesisError("LLM JSON response must be a top-level object.")

    return parsed
