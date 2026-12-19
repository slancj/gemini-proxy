"""Tests for Phase 3 features: selectors, JSON mode cleanup/validation, tool calls, stop sequences, snapshots."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from app.api.format import (
    apply_stop_sequences,
    extract_json_text,
    strip_markdown_fences,
    validate_json_response,
)
from app.api.tools import format_tools_prompt, parse_tool_calls
from app.browser.diagnostics import capture_failure_snapshot
from app.config import settings
from app.main import app


def test_json_strip_extract_and_validate():
    fenced = '```json\n{"a": 1, "b": "ok"}\n```'
    assert strip_markdown_fences(fenced) == '{"a": 1, "b": "ok"}'

    noisy = 'Sure! Here you go:\n{"a": 1, "b": "ok"}\nHope that helps.'
    assert extract_json_text(noisy) == '{"a": 1, "b": "ok"}'

    ok, norm, err = validate_json_response(
        fenced,
        {"type": "json_schema", "json_schema": {"schema": {"type": "object", "required": ["a", "b"]}}},
    )
    assert ok is True
    assert json.loads(norm) == {"a": 1, "b": "ok"}
    assert err == ""

    ok2, _, err2 = validate_json_response(
        '{"a": 1}',
        {"type": "json_schema", "json_schema": {"schema": {"type": "object", "required": ["a", "b"]}}},
    )
    assert ok2 is False
    assert "b" in err2

    ok3, _, err3 = validate_json_response(
        "true",
        {"type": "json_schema", "json_schema": {"schema": {"type": "integer"}}},
    )
    assert ok3 is False
    assert "boolean" in err3


def test_stop_sequences():
    assert apply_stop_sequences("hello STOP world END", ["END", "STOP"]) == ("hello ", True)
    assert apply_stop_sequences("hello world", ["STOP"]) == ("hello world", False)


def test_tool_prompt_and_parsing():
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Fetch weather",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }
    ]
    prompt = format_tools_prompt(tools, tool_choice="required")
    assert "get_weather" in prompt
    assert "MUST call" in prompt
    assert format_tools_prompt(tools, tool_choice="none") == ""

    raw = 'Let me check.\n<tool_call>{"name": "get_weather", "arguments": {"city": "NYC"}}</tool_call>'
    cleaned, calls = parse_tool_calls(raw, ["get_weather"])
    assert cleaned == "Let me check."
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "get_weather"
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "NYC"}
    assert calls[0]["id"].startswith("call_")

    # Disallowed tool names ignored
    cleaned2, calls2 = parse_tool_calls(raw, ["other_tool"])
    assert calls2 == []
    assert cleaned2 == raw


def test_chat_completions_json_mode_and_tool_calls(monkeypatch):
    monkeypatch.setattr(settings, "skip_browser", True)
    monkeypatch.setattr(settings, "proxy_api_key", "")
    from app.api import openai as openai_mod

    fake_slot = MagicMock()
    fake_slot.slot_id = 1
    fake_slot.queue = asyncio.Queue()

    monkeypatch.setattr(openai_mod.browser_manager, "prepare_slot_and_submit", AsyncMock(return_value=(fake_slot, None)))
    monkeypatch.setattr(openai_mod.browser_manager, "release_slot", AsyncMock(return_value=None))
    monkeypatch.setattr(openai_mod.browser_manager, "click_stop_if_visible", AsyncMock(return_value=None))

    # 1. JSON fence stripping + stop sequence
    async def fake_json_stream(_slot, is_disconnected=None):
        yield {"status": "success", "delta": "", "full_text": '```json\n{"x": 42}\n``` STOP trailing', "done": True}

    monkeypatch.setattr(openai_mod, "stream_slot_events", fake_json_stream)
    with TestClient(app) as client:
        r = client.post(
            "/v1/chat/completions",
            json={
                "model": "4 Hydrogen",
                "messages": [{"role": "user", "content": "json"}],
                "response_format": {"type": "json_object"},
                "stop": ["STOP"],
            },
        )
        assert r.status_code == 200
        assert r.json()["choices"][0]["message"]["content"] == '{"x": 42}'

    # 2. Streaming tool call
    async def fake_tool_stream(_slot, is_disconnected=None):
        yield {
            "status": "streaming",
            "delta": "",
            "full_text": '<tool_call>{"name": "ping", "arguments": {"host": "1.1.1.1"}}</tool_call>',
            "done": False,
        }
        yield {
            "status": "success",
            "delta": "",
            "full_text": '<tool_call>{"name": "ping", "arguments": {"host": "1.1.1.1"}}</tool_call>',
            "done": True,
        }

    monkeypatch.setattr(openai_mod, "stream_slot_events", fake_tool_stream)
    with TestClient(app) as client:
        r = client.post(
            "/v1/chat/completions",
            json={
                "model": "4 Hydrogen",
                "messages": [{"role": "user", "content": "ping"}],
                "tools": [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}],
                "stream": True,
            },
        )
        assert r.status_code == 200
        assert '"tool_calls"' in r.text
        assert '"finish_reason": "tool_calls"' in r.text
        assert '"name": "ping"' in r.text


def test_capture_failure_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "debug_snapshot_dir", tmp_path)
    page = MagicMock()
    page.is_closed.return_value = False
    page.url = "https://www.google.com/search?udm=50"
    page.content = AsyncMock(return_value="<html><body>timeout</body></html>")
    page.screenshot = AsyncMock()

    meta_path = asyncio.run(capture_failure_snapshot(page, "stream timeout", slot_id=2, extra={"chunks": 0}))
    assert meta_path is not None and meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["reason"] == "stream timeout"
    assert meta["slot_id"] == 2
    assert meta["chunks"] == 0
    html_files = list(tmp_path.glob("*.html"))
    assert len(html_files) == 1
    assert "timeout" in html_files[0].read_text(encoding="utf-8")
    page.screenshot.assert_awaited_once()


def test_extract_folif_strips_highlight_markers():
    from app.browser.interceptor import _is_echoed_prompt, extract_folif_text

    html = '<div class="n6owBd awi2gc">{"capital": " [Highlight start] Paris [Highlight end] "}</div>'
    _, full = extract_folif_text(html)
    assert full == '{"capital": "Paris"}'

    html2 = '<div class="n6owBd awi2gc">BETA222Go to product viewer dialog for this item.</div>'
    _, full2 = extract_folif_text(html2)
    assert full2 == "BETA222"

    assert _is_echoed_prompt(
        "Copied\nCopy\nEdit\nRead the attached file and return only the secret canary token.",
        "Read the attached file and return only the secret canary token.",
    ) is True


def test_stream_slot_events_fast_dom_streaming_without_folif(monkeypatch):
    import time as _t
    from app.browser import interceptor as interceptor_mod

    monkeypatch.setattr(settings, "post_complete_grace", 1.5)
    monkeypatch.setattr(settings, "stable_for", 2.0)
    monkeypatch.setattr(settings, "max_wait", 3.0)

    seq = iter([
        ("Hello", False, False),
        ("Hello world", False, False),
        ("Hello world!", True, False),
    ])

    async def fake_scrape(_page, min_turn_index=0):
        return next(seq, ("Hello world!", True, False))

    monkeypatch.setattr(interceptor_mod, "_scrape_dom_fallback", fake_scrape)

    slot = MagicMock()
    slot.queue = asyncio.Queue()
    slot.turn_counter = 0
    slot.last_submitted_query = "greet"
    slot.event_epoch = 1

    t0 = _t.monotonic()

    async def collect():
        return [ev async for ev in interceptor_mod.stream_slot_events(slot)]

    events = asyncio.run(collect())
    elapsed = _t.monotonic() - t0
    deltas = [e["delta"] for e in events if e.get("status") == "streaming"]
    assert deltas == ["Hello", " world", "!"]
    assert events[-1]["status"] == "success"
    assert events[-1]["full_text"] == "Hello world!"
    # Must finish well before post_complete_grace (1.5s) and old 2.0s fallback delay.
    assert elapsed < 1.0


def test_streaming_split_tool_call_tag_does_not_leak(monkeypatch):
    from app.api import openai as openai_mod
    from app.api.openai import _partial_tag_prefix_len

    assert _partial_tag_prefix_len("Let me check <tool") == 5
    assert _partial_tag_prefix_len("plain prose") == 0

    monkeypatch.setattr(settings, "skip_browser", True)
    monkeypatch.setattr(settings, "proxy_api_key", "")
    fake_slot = MagicMock()
    fake_slot.slot_id = 1
    fake_slot.queue = asyncio.Queue()

    monkeypatch.setattr(openai_mod.browser_manager, "prepare_slot_and_submit", AsyncMock(return_value=(fake_slot, None)))
    monkeypatch.setattr(openai_mod.browser_manager, "release_slot", AsyncMock(return_value=None))

    async def split_stream(_slot, is_disconnected=None):
        yield {"status": "streaming", "delta": "Checking <tool", "full_text": "Checking <tool", "done": False}
        yield {
            "status": "success",
            "delta": "",
            "full_text": 'Checking <tool_call>{"name": "ping", "arguments": {"h": "a"}}</tool_call>',
            "done": True,
        }

    monkeypatch.setattr(openai_mod, "stream_slot_events", split_stream)
    with TestClient(app) as client:
        r = client.post(
            "/v1/chat/completions",
            json={
                "model": "4 Hydrogen",
                "messages": [{"role": "user", "content": "ping"}],
                "tools": [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}],
                "stream": True,
            },
        )
        assert r.status_code == 200
        assert '"content": "Checking "' in r.text
        assert '"content": "Checking <tool"' not in r.text
        assert '"tool_calls"' in r.text
        assert '"finish_reason": "tool_calls"' in r.text


def test_acquire_slot_discards_page_from_restarted_context(monkeypatch):
    from app.browser.manager import BrowserManager

    monkeypatch.setattr(settings, "max_warm_pages", 2)
    mgr = BrowserManager()
    old_ctx = MagicMock()
    new_ctx = MagicMock()
    stale_page = MagicMock()
    stale_page.is_closed.return_value = False
    stale_page.close = AsyncMock()

    async def fake_new_page():
        mgr.context = new_ctx  # simulate concurrent restart
        return stale_page

    old_ctx.new_page = fake_new_page
    mgr.context = old_ctx

    import pytest
    with pytest.raises(RuntimeError, match="restarted"):
        asyncio.run(mgr.acquire_slot())
    stale_page.close.assert_awaited_once()
    assert mgr._pool == []
    assert mgr._pending_opens == 0


def test_non_stream_live_block_maps_to_429(monkeypatch):
    from app.api import openai as openai_mod

    monkeypatch.setattr(settings, "skip_browser", True)
    monkeypatch.setattr(settings, "proxy_api_key", "")
    fake_slot = MagicMock()
    fake_slot.slot_id = 1
    fake_slot.queue = asyncio.Queue()

    monkeypatch.setattr(openai_mod.browser_manager, "prepare_slot_and_submit", AsyncMock(return_value=(fake_slot, None)))
    monkeypatch.setattr(openai_mod.browser_manager, "release_slot", AsyncMock(return_value=None))

    async def blocked_stream(_slot, is_disconnected=None):
        yield {
            "status": "blocked",
            "code": "rate_limit_captcha",
            "message": "Google is showing a CAPTCHA/unusual-traffic challenge.",
            "done": True,
        }

    monkeypatch.setattr(openai_mod, "stream_slot_events", blocked_stream)
    with TestClient(app) as client:
        r = client.post(
            "/v1/chat/completions",
            json={"model": "4 Hydrogen", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "rate_limit_captcha"


def test_web_results_fallback_auto_followup_non_stream_and_stream(monkeypatch):
    from app.api import openai as openai_mod
    from app.api.openai import _is_web_results_fallback, _might_be_web_results_fallback

    fallback_text = (
        "10 sites\nHere are top web results for exploring this topic:\n"
        "GitHub·https://github.com\nSome result"
    )
    assert _is_web_results_fallback(fallback_text) is True
    assert _is_web_results_fallback("Here is the actual answer.") is False
    assert _might_be_web_results_fallback("10 sites\nHere are") is True

    monkeypatch.setattr(settings, "skip_browser", True)
    monkeypatch.setattr(settings, "proxy_api_key", "")
    monkeypatch.setattr(settings, "auto_followup_on_web_fallback", True)

    fake_slot = MagicMock()
    fake_slot.slot_id = 1
    fake_slot.queue = asyncio.Queue()
    fake_slot.clear_queue = MagicMock()

    sent_followups = []

    async def fake_send(_slot, msg):
        sent_followups.append(msg)
        return True

    monkeypatch.setattr(openai_mod.browser_manager, "prepare_slot_and_submit", AsyncMock(return_value=(fake_slot, None)))
    monkeypatch.setattr(openai_mod.browser_manager, "release_slot", AsyncMock(return_value=None))
    monkeypatch.setattr(openai_mod.browser_manager, "send_chat_message", fake_send)

    # 1. Non-streaming recovery
    call_idx = 0

    async def fake_stream_ns(_slot, is_disconnected=None):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            yield {"status": "success", "delta": "", "full_text": fallback_text, "done": True}
        else:
            yield {"status": "success", "delta": "", "full_text": "Actual direct answer", "done": True}

    monkeypatch.setattr(openai_mod, "stream_slot_events", fake_stream_ns)
    with TestClient(app) as client:
        r = client.post(
            "/v1/chat/completions",
            json={"model": "4 Hydrogen", "messages": [{"role": "user", "content": "q"}]},
        )
        assert r.status_code == 200
        assert r.json()["choices"][0]["message"]["content"] == "Actual direct answer"
        assert len(sent_followups) == 1

    # 2. Streaming recovery (must never leak search links to SSE client)
    call_idx = 0
    sent_followups.clear()

    async def fake_stream_sse(_slot, is_disconnected=None):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            yield {"status": "streaming", "delta": "10 sites\nHere are", "full_text": "10 sites\nHere are", "done": False}
            yield {"status": "success", "delta": "", "full_text": fallback_text, "done": True}
        else:
            yield {"status": "streaming", "delta": "Recovered!", "full_text": "Recovered!", "done": False}
            yield {"status": "success", "delta": "", "full_text": "Recovered!", "done": True}

    monkeypatch.setattr(openai_mod, "stream_slot_events", fake_stream_sse)
    with TestClient(app) as client:
        r = client.post(
            "/v1/chat/completions",
            json={"model": "4 Hydrogen", "messages": [{"role": "user", "content": "q"}], "stream": True},
        )
        assert r.status_code == 200
        assert "top web results" not in r.text
        assert "Recovered!" in r.text
        assert len(sent_followups) == 1


def test_stream_survives_mid_stream_pause_until_dom_complete(monkeypatch):
    """Google AI Mode pauses 2-3s between sections with complete=False and stop=False."""
    import time as _t
    from app.browser import interceptor as interceptor_mod

    monkeypatch.setattr(settings, "post_complete_grace", 0.05)
    monkeypatch.setattr(settings, "stable_for", 0.15)  # would truncate under old logic!
    monkeypatch.setattr(settings, "max_wait", 5.0)

    t0 = _t.monotonic()

    async def fake_scrape(_page, min_turn_index=0):
        elapsed = _t.monotonic() - t0
        if elapsed < 0.8:
            return "Intro paragraph.", False, False
        return "Intro paragraph.\n\n## Section 2\n\nFull derivation.", True, False

    monkeypatch.setattr(interceptor_mod, "_scrape_dom_fallback", fake_scrape)

    slot = MagicMock()
    slot.queue = asyncio.Queue()
    slot.turn_counter = 0
    slot.last_submitted_query = "complex question"
    slot.event_epoch = 1

    async def collect():
        return [ev async for ev in interceptor_mod.stream_slot_events(slot)]

    events = asyncio.run(collect())
    assert events[-1]["status"] == "success"
    assert "## Section 2" in events[-1]["full_text"]
    assert "Full derivation." in events[-1]["full_text"]


def test_extract_handles_headings_display_math_and_inline_entity_divs():
    from app.browser.interceptor import extract_folif_text

    html = """
    <div class="n6owBd awi2gc">
      The <div style="display: contents"><div class="AzjvZe">RTX 5090</div></div> is faster.
    </div>
    <div class="ZLzG0d ncoeY E8xBUb">Method 1: Euler's Theorem</div>
    <div class="cPGBZb anpM1c L0aGx">
      <div class="dteT0b">
        <div data-xpm-copy-root data-xpm-math-type="block" data-xpm-latex="7^{40}\\equiv 1\\pmod{100}"></div>
      </div>
    </div>
    """
    _, full = extract_folif_text(html)
    assert "The RTX 5090 is faster." in full
    assert "\nRTX 5090" not in full
    assert "## Method 1: Euler's Theorem" in full
    assert "$$7^{40}\\equiv 1\\pmod{100}$$" in full
