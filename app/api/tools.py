"""Prompt-based OpenAI tool-calling shim for Google Search AI Mode."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL | re.IGNORECASE)


def extract_tool_names(tools: Any) -> list[str]:
    """Returns declared function tool names from an OpenAI `tools` payload."""
    if not isinstance(tools, list):
        return []
    names: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if tool.get("type") == "function" else tool
        if isinstance(fn, dict) and fn.get("name"):
            names.append(str(fn["name"]))
    return names


def format_tools_prompt(tools: Any, tool_choice: Any = None) -> str:
    """Formats OpenAI tool specs into a concise system-level instruction block."""
    if not isinstance(tools, list) or not tools or tool_choice == "none":
        return ""

    specs: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
        elif tool.get("name"):
            fn = tool
        else:
            continue
        specs.append(
            {
                "name": fn.get("name"),
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
            }
        )
    if not specs:
        return ""

    rule = "You may call a tool when needed, or reply normally."
    if tool_choice == "required":
        rule = "You MUST call at least one tool in your response."
    elif isinstance(tool_choice, dict):
        forced = ((tool_choice.get("function") or {}).get("name")) or tool_choice.get("name")
        if forced:
            rule = f"You MUST call the tool '{forced}'."

    return (
        "Available tools (JSON schemas):\n"
        + json.dumps(specs, ensure_ascii=False, indent=2)
        + f"\n\nTool calling rules: {rule}\n"
        "When calling a tool, emit one or more blocks using EXACTLY this format "
        "(valid JSON inside the tags, no markdown fences):\n"
        '<tool_call>{"name": "<tool_name>", "arguments": {<args>}}</tool_call>'
    )


def parse_tool_calls(text: str, allowed_names: list[str] | None = None) -> tuple[str, list[dict]]:
    """Extracts `<tool_call>{...}</tool_call>` blocks into OpenAI `tool_calls` entries.

    Returns `(remaining_text, tool_calls)`.
    """
    if not text or "<tool_call>" not in text.lower():
        return text, []

    allowed = set(allowed_names) if allowed_names else None
    calls: list[dict] = []
    spans_to_remove: list[tuple[int, int]] = []

    for match in _TOOL_CALL_RE.finditer(text):
        raw = match.group(1).strip()
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        name = str(obj.get("name") or "").strip()
        if not name:
            continue
        if allowed is not None and name not in allowed:
            continue
        args = obj.get("arguments", {})
        if isinstance(args, str):
            args_str = args
        else:
            args_str = json.dumps(args, ensure_ascii=False)
        calls.append(
            {
                "id": "call_" + uuid.uuid4().hex[:24],
                "type": "function",
                "function": {"name": name, "arguments": args_str},
            }
        )
        spans_to_remove.append(match.span())

    if not calls:
        return text, []

    pieces: list[str] = []
    cursor = 0
    for start, end in spans_to_remove:
        pieces.append(text[cursor:start])
        cursor = end
    pieces.append(text[cursor:])
    cleaned = "".join(pieces).strip()
    return cleaned, calls
