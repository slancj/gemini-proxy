"""JSON-mode fence stripping, extraction, basic validation, and stop-sequence helpers."""

from __future__ import annotations

import json
import re
from typing import Any

_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def strip_markdown_fences(text: str) -> str:
    """Unwraps a single outer markdown code fence when present."""
    raw = (text or "").strip()
    m = _FENCE_RE.match(raw)
    return m.group(1).strip() if m else raw


def extract_json_text(text: str) -> str:
    """Attempts to isolate a valid JSON object/array from noisy model output."""
    cleaned = strip_markdown_fences(text)
    if not cleaned:
        return ""
    try:
        json.loads(cleaned)
        return cleaned
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch not in "{[":
            continue
        try:
            _obj, end = decoder.raw_decode(cleaned, idx)
            return cleaned[idx:end].strip()
        except json.JSONDecodeError:
            continue
    return cleaned


_JSON_TYPE_MAP = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


def validate_json_response(text: str, response_format: dict | None) -> tuple[bool, str, str]:
    """Validates `text` against `json_object` or basic `json_schema`.

    Returns `(ok, normalized_text, error_message)`.
    """
    candidate = extract_json_text(text)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        return False, candidate, f"Invalid JSON: {exc.msg} at position {exc.pos}."

    if isinstance(response_format, dict) and response_format.get("type") == "json_schema":
        schema_wrap = response_format.get("json_schema") or {}
        schema = schema_wrap.get("schema") if isinstance(schema_wrap, dict) else None
        if isinstance(schema, dict):
            err = _check_basic_schema(parsed, schema)
            if err:
                return False, candidate, err

    return True, candidate, ""


def _check_basic_schema(value: Any, schema: dict) -> str | None:
    expected = schema.get("type")
    if isinstance(expected, str) and expected in _JSON_TYPE_MAP:
        py_type = _JSON_TYPE_MAP[expected]
        if expected in ("integer", "number") and isinstance(value, bool):
            return f"Expected JSON type '{expected}', got boolean."
        if not isinstance(value, py_type):
            return f"Expected JSON type '{expected}', got {type(value).__name__}."
    if isinstance(value, dict):
        required = schema.get("required") or []
        if isinstance(required, list):
            missing = [k for k in required if k not in value]
            if missing:
                return f"Missing required key(s): {', '.join(str(k) for k in missing)}."
    return None


def normalize_stop_sequences(stop: Any) -> list[str]:
    """Normalizes OpenAI `stop` parameter (string or list of strings)."""
    if not stop:
        return []
    if isinstance(stop, str):
        return [stop] if stop else []
    if isinstance(stop, list):
        return [s for s in stop if isinstance(s, str) and s]
    return []


def apply_stop_sequences(text: str, stops: list[str]) -> tuple[str, bool]:
    """Truncates `text` at the earliest occurrence of any stop string."""
    if not text or not stops:
        return text, False
    best_idx: int | None = None
    for s in stops:
        idx = text.find(s)
        if idx != -1 and (best_idx is None or idx < best_idx):
            best_idx = idx
    if best_idx is None:
        return text, False
    return text[:best_idx], True
