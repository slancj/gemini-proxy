"""Tests for selectolax HTML extraction and FastAPI OpenAI routes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from app.browser.interceptor import extract_folif_text
from app.config import settings
from app.main import app


def test_extract_folif_text_selectolax():
    html = """
    )]}'
    <div data-target-container-id="5">
      <div data-subtree="aimfl">Short answer</div>
      <div class="n6owBd awi2gc">You sent: 1 image and said: hi\n\nActual reply</div>
      <pre>print("&lt;div&gt;hello&lt;/div&gt;")</pre>
      <button aria-label="Copy text">Copy</button>
    </div>
    """
    short, full = extract_folif_text(html)
    assert short == "Short answer"
    assert "Actual reply" in full
    assert "You sent:" not in full
    assert "Copy" not in full
    assert 'print("<div>hello</div>")' in full


def test_extract_folif_preserves_code_blocks_and_latex():
    html = """
    <div data-target-container-id="5">
      <div class="n6owBd awi2gc">Here is the <strong>quadratic formula</strong> in LaTeX.</div>
      <div class="n6owBd awi2gc">
        <div data-xpm-copy-root data-xpm-math-type="block">
          <img data-xpm-latex="x=\\frac{-b\\pm\\sqrt{b^2-4ac}}{2a}" src="data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==">
          <math><semantics><mrow><mi>x</mi></mrow><annotation encoding="text/plain">x equals the fraction with numerator</annotation></semantics></math>
        </div>
      </div>
      <div class="rq1a2">
        <div class="a2TNg"><div class="GlO4G">python</div></div>
        <div class="PGvq2d"><pre><code><span class="k">import</span><span> </span><span class="n">cmath</span>
<span class="k">def</span><span> </span><span class="n">f</span>(x):
    <span class="k">return</span> x</code></pre></div>
      </div>
      <ul class="XSq4R">
        <li>Check if <span data-xpm-copy-root data-xpm-math-type="inline" data-xpm-latex="a = 0"><math><annotation encoding="text/plain">a equals 0</annotation></math></span> first.</li>
      </ul>
    </div>
    """
    _, full = extract_folif_text(html)
    assert "Here is the quadratic formula in LaTeX." in full
    assert "$$x=\\frac{-b\\pm\\sqrt{b^2-4ac}}{2a}$$" in full
    assert "fraction with numerator" not in full
    assert "```python\nimport cmath\ndef f(x):\n    return x\n```" in full
    assert "• Check if $a = 0$ first." in full


def test_openai_models_and_chat_completions(monkeypatch):
    monkeypatch.setattr(settings, "skip_browser", True)
    monkeypatch.setattr(settings, "proxy_api_key", "")

    from app.api import openai as openai_mod

    fake_slot = MagicMock()
    fake_slot.slot_id = 1
    fake_slot.queue = asyncio.Queue()

    monkeypatch.setattr(
        openai_mod.browser_manager,
        "prepare_slot_and_submit",
        AsyncMock(return_value=(fake_slot, None)),
    )
    monkeypatch.setattr(
        openai_mod.browser_manager,
        "release_slot",
        AsyncMock(return_value=None),
    )

    async def fake_stream(slot):
        yield {"status": "streaming", "delta": "Hello ", "full_text": "Hello ", "done": False}
        yield {"status": "success", "delta": "", "full_text": "Hello world!", "done": True}

    monkeypatch.setattr(openai_mod, "stream_slot_events", fake_stream)

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["ready"] is True

        models = client.get("/v1/models")
        assert models.status_code == 200
        assert any(m["id"] == "4 Hydrogen" for m in models.json()["data"])

        resp = client.post(
            "/v1/chat/completions",
            json={"model": "4 Hydrogen", "messages": [{"role": "user", "content": "hi"}], "stream": False},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["choices"][0]["message"]["content"] == "Hello world!"

        sse_resp = client.post(
            "/v1/chat/completions",
            json={"model": "4 Hydrogen", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        assert sse_resp.status_code == 200
        assert "data: [DONE]" in sse_resp.text
        assert '"content": "Hello "' in sse_resp.text
        assert '"content": "world!"' in sse_resp.text


def test_stream_slot_events_waits_for_part2_when_stop_visible(monkeypatch):
    from app.browser import interceptor as interceptor_mod

    monkeypatch.setattr(settings, "post_complete_grace", 0.05)
    monkeypatch.setattr(settings, "stable_for", 0.1)
    monkeypatch.setattr(settings, "max_wait", 2.0)

    slot = MagicMock()
    slot.queue = asyncio.Queue()
    slot.turn_counter = 0

    calls = 0

    async def fake_dom_scrape(_page, min_turn_index=0):
        nonlocal calls
        assert min_turn_index == 0
        calls += 1
        if calls == 1:
            return "Because today is", False, True
        return "Because today is Sunday, markets are closed.", True, False

    monkeypatch.setattr(interceptor_mod, "_scrape_dom_fallback", fake_dom_scrape)

    slot.queue.put_nowait({"type": "start"})
    slot.queue.put_nowait(
        {"type": "chunk", "chunk": '<div data-target-container-id="5"><div class="n6owBd awi2gc">Because today is</div></div>'}
    )
    slot.queue.put_nowait({"type": "end"})

    async def collect():
        events = []
        async for ev in interceptor_mod.stream_slot_events(slot):
            events.append(ev)
        return events

    events = asyncio.run(collect())
    final = events[-1]
    assert final["done"] is True
    assert final["status"] == "success"
    assert final["full_text"] == "Because today is Sunday, markets are closed."


def test_split_query_chunks():
    from app.browser.manager import split_query_chunks

    assert split_query_chunks("short prompt", 7500) == ["short prompt"]

    long_text = "".join(f"Line {i:04d}: alpha beta.\n" for i in range(500))
    chunks = split_query_chunks(long_text, 7500)
    assert len(chunks) == 2
    assert chunks[0].startswith("[Part 1/2")
    assert chunks[1].startswith("[Part 2/2")
    assert all(len(c) < 8000 for c in chunks)
    assert "Line 0499: alpha beta." in chunks[1]


def test_extract_folif_ignores_ui_chrome():
    for snippet in (
        "Shared\n0 files\n\nShow all",
        "Shared\n0 files\n\nShow allShow less",
    ):
        html = f'<div class="n6owBd awi2gc">{snippet}</div>'
        short, full = extract_folif_text(html)
        assert short == ""
        assert full == ""


def test_stream_slot_events_ignores_non_prefix_dom_overwrite(monkeypatch):
    from app.browser import interceptor as interceptor_mod

    monkeypatch.setattr(settings, "post_complete_grace", 0.05)
    monkeypatch.setattr(settings, "stable_for", 0.1)
    monkeypatch.setattr(settings, "max_wait", 1.0)

    slot = MagicMock()
    slot.queue = asyncio.Queue()
    slot.turn_counter = 2

    seen_turn_indices = []

    async def fake_dom_scrape(_page, min_turn_index=0):
        seen_turn_indices.append(min_turn_index)
        # Longer than emitted_full, but does NOT start with emitted_full (e.g. extra chrome wrapper).
        return "Extra wrapper text + Clean answer from folif stream.", True, False

    monkeypatch.setattr(interceptor_mod, "_scrape_dom_fallback", fake_dom_scrape)

    slot.queue.put_nowait({"type": "start"})
    slot.queue.put_nowait(
        {"type": "chunk", "chunk": '<div data-target-container-id="5"><div class="n6owBd awi2gc">Clean answer from folif stream.</div></div>'}
    )
    slot.queue.put_nowait({"type": "end"})

    async def collect():
        return [ev async for ev in interceptor_mod.stream_slot_events(slot)]

    events = asyncio.run(collect())
    assert seen_turn_indices == [2]
    final = events[-1]
    assert final["status"] == "success"
    assert final["full_text"] == "Clean answer from folif stream."
