"""Regression tests for resilience, locking, security, and API hardening."""

from __future__ import annotations

import asyncio
import io
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.attachments.lens import prepare_lens_jpeg
from app.attachments.loader import Attachment, _resolve_global_ip
from app.browser import interceptor as interceptor_mod
from app.browser.manager import BrowserManager, PageSlot, SubmitError
from app.config import settings
from app.main import app


def test_stream_slot_events_drops_stale_epoch_events(monkeypatch):
    monkeypatch.setattr(settings, "post_complete_grace", 0.05)
    monkeypatch.setattr(settings, "stable_for", 0.1)
    monkeypatch.setattr(settings, "max_wait", 1.5)

    slot = PageSlot(slot_id=1, page=MagicMock(), event_epoch=2)
    slot.queue.put_nowait({"type": "start", "epoch": 1})
    slot.queue.put_nowait({"type": "chunk", "epoch": 1, "chunk": "<div data-target-container-id='5'><p>STALE</p></div>"})
    slot.queue.put_nowait({"type": "end", "epoch": 1})

    slot.queue.put_nowait({"type": "start", "epoch": 2})
    slot.queue.put_nowait({"type": "chunk", "epoch": 2, "chunk": "<div data-target-container-id='5'><p>FRESH</p></div>"})
    slot.queue.put_nowait({"type": "end", "epoch": 2})

    monkeypatch.setattr(interceptor_mod, "_scrape_dom_fallback", AsyncMock(return_value=("FRESH", True, False)))

    async def collect():
        return [ev async for ev in interceptor_mod.stream_slot_events(slot)]

    events = asyncio.run(collect())
    assert events[-1]["status"] == "success"
    assert events[-1]["full_text"] == "FRESH"
    assert all("STALE" not in (e.get("full_text") or "") for e in events)


def test_stream_slot_events_debounces_html_parsing(monkeypatch):
    monkeypatch.setattr(settings, "parse_min_interval", 0.5)
    monkeypatch.setattr(settings, "post_complete_grace", 0.05)
    monkeypatch.setattr(settings, "stable_for", 0.1)
    monkeypatch.setattr(settings, "max_wait", 2.0)

    parse_calls = 0
    orig_extract = interceptor_mod.extract_folif_text

    def counting_extract(raw_html: str):
        nonlocal parse_calls
        parse_calls += 1
        return orig_extract(raw_html)

    monkeypatch.setattr(interceptor_mod, "extract_folif_text", counting_extract)
    monkeypatch.setattr(interceptor_mod, "_scrape_dom_fallback", AsyncMock(return_value=("", True, False)))

    slot = PageSlot(slot_id=1, page=MagicMock(), event_epoch=1)
    slot.queue.put_nowait({"type": "start", "epoch": 1})
    for i in range(40):
        slot.queue.put_nowait(
            {"type": "chunk", "epoch": 1, "chunk": f"<div data-target-container-id='5'><p>word{i}</p></div>"}
        )
    slot.queue.put_nowait({"type": "end", "epoch": 1})

    async def collect():
        return [ev async for ev in interceptor_mod.stream_slot_events(slot)]

    events = asyncio.run(collect())
    assert events[-1]["status"] == "success"
    assert "word39" in events[-1]["full_text"]
    assert parse_calls < 10


def test_stream_slot_events_respects_disconnect():
    slot = PageSlot(slot_id=1, page=MagicMock(), event_epoch=1)
    disconnected = AsyncMock(return_value=True)

    async def collect():
        return [ev async for ev in interceptor_mod.stream_slot_events(slot, is_disconnected=disconnected)]

    events = asyncio.run(collect())
    assert len(events) == 1
    assert events[0]["status"] == "cancelled"
    assert events[0]["done"] is True


def test_on_folif_event_bounded_queue_drops_oldest(monkeypatch):
    monkeypatch.setattr(settings, "max_queue_size", 2)
    mgr = BrowserManager()
    page = MagicMock()
    slot = PageSlot(slot_id=1, page=page, event_epoch=3)
    mgr._page_to_slot[page] = slot

    # Stale epoch ignored
    mgr._on_folif_event({"page": page}, {"type": "chunk", "chunk": "stale", "epoch": 2})
    assert slot.queue.qsize() == 0

    for i in range(4):
        mgr._on_folif_event({"page": page}, {"type": "chunk", "chunk": f"c{i}", "epoch": 3})
    assert slot.queue.qsize() == 2
    assert mgr.metrics()["queue_drops"] == 2
    assert slot.queue.get_nowait()["chunk"] == "c2"
    assert slot.queue.get_nowait()["chunk"] == "c3"


def test_circuit_breaker_opens_on_repeated_captcha(monkeypatch):
    monkeypatch.setattr(settings, "skip_browser", True)
    monkeypatch.setattr(settings, "circuit_breaker_threshold", 2)
    monkeypatch.setattr(settings, "circuit_breaker_cooldown", 30.0)

    mgr = BrowserManager()
    mgr.ready_event.set()

    err1 = mgr._classify_send_error("Google is showing a CAPTCHA/unusual-traffic challenge")
    assert isinstance(err1, SubmitError)
    assert err1.status_code == 429
    assert err1.retry_after is None

    err2 = mgr._classify_send_error("Google is showing a CAPTCHA/unusual-traffic challenge")
    assert err2.status_code == 429
    assert err2.retry_after == 30

    slot, blocked_err = asyncio.run(mgr.prepare_slot_and_submit("hello"))
    assert slot is None
    assert isinstance(blocked_err, SubmitError)
    assert blocked_err.status_code == 429
    assert blocked_err.code == "circuit_open"
    assert mgr.metrics()["captcha_hits"] == 2


def test_models_404_metrics_threads_and_body_limit(monkeypatch):
    monkeypatch.setattr(settings, "skip_browser", True)
    monkeypatch.setattr(settings, "proxy_api_key", "")
    monkeypatch.setattr(settings, "max_request_bytes", 1024)

    from app.api import openai as openai_mod

    monkeypatch.setattr(openai_mod.browser_manager, "delete_thread", AsyncMock(side_effect=[True, False]))

    with TestClient(app) as client:
        assert client.get("/v1/models/4 Hydrogen").status_code == 200
        assert client.get("/v1/models/nonexistent-model").status_code == 404
        assert client.get("/metrics").status_code == 200
        assert client.delete("/v1/threads/t1").status_code == 200
        assert client.delete("/v1/threads/missing").status_code == 404

        too_big = client.post(
            "/v1/chat/completions",
            content="x" * 2048,
            headers={"content-type": "application/json", "content-length": "2048"},
        )
        assert too_big.status_code == 413


def test_error_status_mapping_and_retry_after(monkeypatch):
    monkeypatch.setattr(settings, "skip_browser", True)
    monkeypatch.setattr(settings, "proxy_api_key", "")

    from app.api import openai as openai_mod

    monkeypatch.setattr(
        openai_mod.browser_manager,
        "prepare_slot_and_submit",
        AsyncMock(
            return_value=(
                None,
                SubmitError(
                    "captcha paused",
                    status_code=429,
                    code="circuit_open",
                    err_type="rate_limit_error",
                    retry_after=45,
                ),
            )
        ),
    )

    with TestClient(app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"model": "4 Hydrogen", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 429
        assert resp.headers.get("retry-after") == "45"
        assert resp.json()["error"]["code"] == "circuit_open"


def test_delete_thread_closes_excess_slot_outside_lock(monkeypatch):
    monkeypatch.setattr(settings, "max_warm_pages", 1)
    mgr = BrowserManager()
    p1, p2 = MagicMock(), MagicMock()
    p1.is_closed.return_value = False
    p2.is_closed.return_value = False
    p2.close = AsyncMock()
    s1 = PageSlot(slot_id=1, page=p1, initialized=True)
    s2 = PageSlot(slot_id=2, page=p2, initialized=True, thread_id="abc")
    mgr._pool = [s1, s2]
    mgr._page_to_slot = {p1: s1, p2: s2}

    assert asyncio.run(mgr.delete_thread("abc")) is True
    assert mgr._pool == [s1]
    p2.close.assert_awaited_once()
    assert asyncio.run(mgr.delete_thread("abc")) is False


def test_resolve_global_ip_blocks_private(monkeypatch):
    monkeypatch.setattr(
        "app.attachments.loader.socket.getaddrinfo",
        lambda *_a, **_kw: [(2, 1, 6, "", ("10.0.0.1", 443))],
    )
    with pytest.raises(ValueError):
        _resolve_global_ip("rebind.example", 443)


def test_prepare_lens_jpeg_enforces_pixel_limit(monkeypatch):
    monkeypatch.setattr(settings, "lens_max_image_pixels", 100)
    buf = io.BytesIO()
    Image.new("RGB", (20, 20), (0, 0, 0)).save(buf, format="PNG")
    att = Attachment(name="big.png", mime="image/png", data=buf.getvalue())
    with pytest.raises(ValueError, match="pixel limit"):
        prepare_lens_jpeg(att)
