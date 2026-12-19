"""Tests for selectolax HTML extraction and FastAPI OpenAI routes."""

import asyncio
import time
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

    async def fake_stream(slot, is_disconnected=None):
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


def test_extract_folif_preserves_search_links():
    html = """
    <div data-target-container-id="5">
      <div class="n6owBd awi2gc">
        See the <a href="https://docs.python.org/3/library/asyncio.html">asyncio docs</a>
        and <a href="/url?q=https%3A%2F%2Fgithub.com%2Ffastapi%2Ffastapi&sa=U">FastAPI repo</a>.
      </div>
    </div>
    """
    _, full = extract_folif_text(html)
    assert "[asyncio docs](https://docs.python.org/3/library/asyncio.html)" in full
    assert "[FastAPI repo](https://github.com/fastapi/fastapi)" in full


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


def test_thread_slot_reuse_and_reset(monkeypatch):
    from app.browser.manager import BrowserManager, PageSlot

    monkeypatch.setattr(settings, "max_warm_pages", 2)
    monkeypatch.setattr(settings, "max_thread_pages", 2)
    monkeypatch.setattr(settings, "max_thread_turns", 10)
    monkeypatch.setattr(settings, "thread_ttl_seconds", 600.0)

    mgr = BrowserManager()
    fake_ctx = MagicMock()
    fake_page_1 = MagicMock()
    fake_page_1.is_closed.return_value = False
    fake_page_1.url = "https://www.google.com/search?udm=50&q=hi"
    fake_page_2 = MagicMock()
    fake_page_2.is_closed.return_value = False
    fake_page_2.url = "https://www.google.com/search?udm=50"
    fake_ctx.new_page = AsyncMock(side_effect=[fake_page_1, fake_page_2])
    mgr.context = fake_ctx

    slot1 = PageSlot(slot_id=1, page=fake_page_1, initialized=True, turn_counter=1)
    mgr._pool.append(slot1)

    async def scenario():
        s1, cont1 = await mgr.acquire_slot(thread_id="pi-t1")
        assert s1 is slot1
        assert cont1 is False
        await mgr.release_slot(s1, keep_thread=True)

        # Follow-up on the same thread reuses the pinned slot as a continuation.
        s2, cont2 = await mgr.acquire_slot(thread_id="pi-t1")
        assert s2 is slot1
        assert cont2 is True
        await mgr.release_slot(s2, keep_thread=True)

        # new_thread=True clears continuation and starts fresh on the slot.
        s3, cont3 = await mgr.acquire_slot(thread_id="pi-t1", new_thread=True)
        assert s3 is slot1
        assert cont3 is False
        await mgr.release_slot(s3, keep_thread=True)

        # A second distinct thread opens a second page up to max_thread_pages=2.
        s4, cont4 = await mgr.acquire_slot(thread_id="pi-t2")
        assert s4 is not slot1
        assert cont4 is False
        assert s4.thread_id == "pi-t2"

    asyncio.run(scenario())


def test_long_prompt_auto_attaches_context_txt(monkeypatch):
    from app.attachments import lens as lens_mod
    from app.browser import manager as manager_mod
    from app.browser.manager import BrowserManager, PageSlot

    monkeypatch.setattr(settings, "max_turn_chars", 100)
    monkeypatch.setattr(settings, "auto_attach_long_prompt", True)
    monkeypatch.setattr(settings, "max_attachments", 10)

    mgr = BrowserManager()
    mgr.ready_event.set()
    fake_page = MagicMock()
    fake_page.is_closed.return_value = False
    fake_page.url = "https://www.google.com/search?udm=50"
    slot = PageSlot(slot_id=1, page=fake_page, initialized=True)
    mgr.context = MagicMock()
    mgr._pool.append(slot)

    attached = []

    async def fake_attach(_page, files):
        attached.extend(files)
        return None

    sent_msgs = []

    async def fake_send(_slot, msg):
        sent_msgs.append(msg)
        return True

    async def fake_stream(_slot):
        yield {"status": "success", "full_text": "READY", "done": True}

    monkeypatch.setattr(lens_mod, "attach_files_to_page", fake_attach)
    monkeypatch.setattr(manager_mod, "stream_slot_events", fake_stream)
    monkeypatch.setattr(mgr, "send_chat_message", fake_send)

    long_prompt = "Question: find the bug.\n" + ("x" * 250)
    slot_out, err = asyncio.run(mgr.prepare_slot_and_submit(long_prompt, force_new=False))
    assert err is None
    assert slot_out is slot
    assert len(attached) == 1
    assert attached[0].name == "context.txt"
    assert attached[0].mime == "text/plain"
    assert attached[0].data == long_prompt.encode("utf-8")
    assert len(sent_msgs) == 1
    assert "context.txt" in sent_msgs[0]


def test_stream_slot_events_ignores_echoed_user_prompt(monkeypatch):
    from app.browser import interceptor as interceptor_mod

    monkeypatch.setattr(settings, "post_complete_grace", 0.05)
    monkeypatch.setattr(settings, "stable_for", 0.1)
    monkeypatch.setattr(settings, "max_wait", 2.8)

    slot = MagicMock()
    slot.queue = asyncio.Queue()
    slot.turn_counter = 0
    slot.last_submitted_query = "Read the attached context.txt file and return the token."

    calls = 0

    async def fake_dom_scrape(_page, min_turn_index=0):
        nonlocal calls
        calls += 1
        if calls == 1:
            return "Read the attached context.txt file and return the token.\nShared\n0 files", False, False
        return "CANARY_TEXT_UPLOAD_7419", True, False

    monkeypatch.setattr(interceptor_mod, "_scrape_dom_fallback", fake_dom_scrape)

    async def collect():
        return [ev async for ev in interceptor_mod.stream_slot_events(slot)]

    events = asyncio.run(collect())
    assert events[-1]["status"] == "success"
    assert events[-1]["full_text"] == "CANARY_TEXT_UPLOAD_7419"


def test_stream_slot_events_allows_short_answer_substring_of_prompt(monkeypatch):
    from app.browser import interceptor as interceptor_mod

    monkeypatch.setattr(settings, "post_complete_grace", 0.05)
    monkeypatch.setattr(settings, "stable_for", 0.1)
    monkeypatch.setattr(settings, "max_wait", 2.0)

    slot = MagicMock()
    slot.queue = asyncio.Queue()
    slot.turn_counter = 0
    slot.last_submitted_query = "Say pong. Nothing else."
    slot.queue.put_nowait({"type": "start"})
    slot.queue.put_nowait({"type": "chunk", "chunk": "<div data-target-container-id='5'><p>pong</p></div>"})
    slot.queue.put_nowait({"type": "end"})

    async def fake_dom_scrape(_page, min_turn_index=0):
        return "pong", True, False

    monkeypatch.setattr(interceptor_mod, "_scrape_dom_fallback", fake_dom_scrape)

    async def collect():
        return [ev async for ev in interceptor_mod.stream_slot_events(slot)]

    events = asyncio.run(collect())
    assert events[-1]["status"] == "success"
    assert events[-1]["full_text"] == "pong"


def _manager_with_fake_slot(url, turn_counter=0, initialized=True):
    from app.browser.manager import BrowserManager, PageSlot

    mgr = BrowserManager()
    mgr.ready_event.set()
    page = MagicMock()
    page.is_closed.return_value = False
    page.url = url
    page.goto = AsyncMock()
    page.reload = AsyncMock()
    slot = PageSlot(slot_id=1, page=page, initialized=initialized, turn_counter=turn_counter)
    mgr.context = MagicMock()
    mgr._pool.append(slot)
    return mgr, slot, page


def test_prepare_skips_initialize_for_clean_home_slot(monkeypatch):
    mgr, slot, _page = _manager_with_fake_slot("https://www.google.com/search?udm=50&sei=abc123")

    init_calls = []

    async def fake_initialize(s, model_name=None):
        init_calls.append(s)

    sent = []

    async def fake_send(_slot, msg):
        sent.append(msg)
        return True

    monkeypatch.setattr(mgr, "initialize_slot", fake_initialize)
    monkeypatch.setattr(mgr, "send_chat_message", fake_send)
    monkeypatch.setattr(mgr, "_chat_input_visible", AsyncMock(return_value=True))

    out, err = asyncio.run(mgr.prepare_slot_and_submit("hello there", force_new=True))
    assert err is None
    assert out is slot
    assert init_calls == []
    assert sent == ["hello there"]


def test_prepare_initializes_dirty_slot(monkeypatch):
    # turn_counter > 0 and URL carries an old query: not a clean home slot.
    mgr, slot, _page = _manager_with_fake_slot(
        "https://www.google.com/search?udm=50&q=old+query", turn_counter=2
    )

    init_calls = []

    async def fake_initialize(s, model_name=None):
        init_calls.append(s)

    sent = []

    async def fake_send(_slot, msg):
        sent.append(msg)
        return True

    monkeypatch.setattr(mgr, "initialize_slot", fake_initialize)
    monkeypatch.setattr(mgr, "send_chat_message", fake_send)
    monkeypatch.setattr(mgr, "_chat_input_visible", AsyncMock(return_value=True))

    out, err = asyncio.run(mgr.prepare_slot_and_submit("fresh question", force_new=True))
    assert err is None
    assert out is slot
    assert init_calls == [slot]
    assert sent == ["fresh question"]


def test_initialize_slot_reload_only_as_fallback(monkeypatch):
    from app.browser.manager import BrowserManager, PageSlot

    mgr = BrowserManager()
    monkeypatch.setattr(mgr, "_select_target_model", AsyncMock(return_value=None))

    # Input appears on first load: no reload.
    page = MagicMock()
    page.is_closed.return_value = False
    page.url = "https://www.google.com/search?udm=50&sei=abc123"
    page.goto = AsyncMock()
    page.reload = AsyncMock()
    slot = PageSlot(slot_id=1, page=page)
    monkeypatch.setattr(mgr, "_chat_input_visible", AsyncMock(return_value=True))
    asyncio.run(mgr.initialize_slot(slot))
    assert page.goto.await_count == 1
    assert page.reload.await_count == 0
    assert slot.initialized is True
    assert slot.turn_counter == 0

    # Input missing on first load: reload once, then proceed.
    page2 = MagicMock()
    page2.is_closed.return_value = False
    page2.url = "https://www.google.com/search?udm=50&sei=abc123"
    page2.goto = AsyncMock()
    page2.reload = AsyncMock()
    slot2 = PageSlot(slot_id=2, page=page2)
    monkeypatch.setattr(mgr, "_chat_input_visible", AsyncMock(side_effect=[False, True]))
    asyncio.run(mgr.initialize_slot(slot2))
    assert page2.goto.await_count == 1
    assert page2.reload.await_count == 1
    assert slot2.initialized is True


def test_chat_input_visible_polls_until_visible():
    from app.browser.manager import BrowserManager

    mgr = BrowserManager()
    page = MagicMock()
    page.evaluate = AsyncMock(side_effect=[False, True])
    assert asyncio.run(mgr._chat_input_visible(page, timeout_ms=2000)) is True

    page.evaluate = AsyncMock(return_value=False)
    assert asyncio.run(mgr._chat_input_visible(page, timeout_ms=50)) is False


def test_dom_fallback_prefers_per_turn_containers_over_main_col():
    from app.browser import interceptor as interceptor_mod

    captured = {}

    async def fake_evaluate(script, arg=None):
        captured["script"] = script
        captured["arg"] = arg
        return {"html": "", "complete": False, "stopVisible": False}

    page = MagicMock()
    page.evaluate = fake_evaluate
    result = asyncio.run(interceptor_mod._scrape_dom_fallback(page, min_turn_index=2))
    assert result == ("", False, False)
    assert captured["arg"] == 2
    script = captured["script"]
    # Per-turn selectors must be tried before the single main-col container,
    # and the turn-index guard must only apply to per-turn containers.
    assert script.index("[data-scope-id='turn']") < script.index("[data-container-id='main-col']")
    assert "if (perTurn && containers.length <= minTurnIndex)" in script


def test_send_chat_message_verifies_submission():
    from app.browser.manager import BrowserManager, PageSlot

    # JS-confirmed send: no Enter press needed.
    mgr = BrowserManager()
    page = MagicMock()
    page.evaluate = AsyncMock(return_value={"ok": True, "sent": True, "needsEnterKey": False})
    page.keyboard.press = AsyncMock()
    slot = PageSlot(slot_id=1, page=page)
    assert asyncio.run(mgr.send_chat_message(slot, "hello")) is True
    page.keyboard.press.assert_not_awaited()

    # Unconfirmed by JS: real Enter press, then box value cleared -> True.
    mgr2 = BrowserManager()
    page2 = MagicMock()
    page2.evaluate = AsyncMock(
        side_effect=[{"ok": False, "reason": "send_not_confirmed", "needsEnterKey": True}, ""]
    )
    page2.keyboard.press = AsyncMock()
    slot2 = PageSlot(slot_id=2, page=page2)
    assert asyncio.run(mgr2.send_chat_message(slot2, "hello")) is True
    page2.keyboard.press.assert_awaited_once()

    # Unconfirmed and box never clears: False (caller re-initializes/retries).
    mgr3 = BrowserManager()
    page3 = MagicMock()
    page3.evaluate = AsyncMock(return_value={"ok": False, "reason": "send_not_confirmed", "needsEnterKey": True})
    page3.keyboard.press = AsyncMock()
    slot3 = PageSlot(slot_id=3, page=page3)
    mgr3._wait_for_input_cleared = AsyncMock(return_value=False)
    assert asyncio.run(mgr3.send_chat_message(slot3, "hello")) is False
    assert slot3.last_send_error == "Google AI chat input box did not submit after Enter."
    assert page3.keyboard.press.await_count == 2

    # Missing input box: fails immediately without pressing Enter.
    mgr4 = BrowserManager()
    page4 = MagicMock()
    page4.evaluate = AsyncMock(return_value={"ok": False, "reason": "no_input_box"})
    page4.keyboard.press = AsyncMock()
    slot4 = PageSlot(slot_id=4, page=page4)
    assert asyncio.run(mgr4.send_chat_message(slot4, "hello")) is False
    assert slot4.last_send_error == "Could not locate the Google AI chat input box."
    page4.keyboard.press.assert_not_awaited()


def test_send_chat_message_hydration_fallback_and_navigation():
    from app.browser.manager import BrowserManager, PageSlot

    # Unhydrated composer: real-keyboard retype fallback is attempted.
    mgr = BrowserManager()
    page = MagicMock()
    page.evaluate = AsyncMock(return_value={"ok": False, "reason": "send_button_disabled", "sent": False})
    page.keyboard.press = AsyncMock()
    slot = PageSlot(slot_id=1, page=page)
    mgr._retype_with_keyboard = AsyncMock(return_value=True)
    assert asyncio.run(mgr.send_chat_message(slot, "hello")) is True
    mgr._retype_with_keyboard.assert_awaited_once_with(page, "hello")

    # Unconfirmed Enter fallback: also falls back to real-keyboard retype when Enter fails.
    mgr2 = BrowserManager()
    page2 = MagicMock()
    page2.evaluate = AsyncMock(return_value={"ok": False, "reason": "send_not_confirmed", "needsEnterKey": True})
    page2.keyboard.press = AsyncMock()
    slot2 = PageSlot(slot_id=2, page=page2)
    mgr2._wait_for_input_cleared = AsyncMock(return_value=False)
    mgr2._retype_with_keyboard = AsyncMock(return_value=True)
    assert asyncio.run(mgr2.send_chat_message(slot2, "hello")) is True
    assert page2.keyboard.press.await_count == 2
    mgr2._retype_with_keyboard.assert_awaited_once_with(page2, "hello")


def test_wait_for_input_cleared_treats_navigation_as_sent():
    from app.browser.manager import BrowserManager

    mgr = BrowserManager()
    page = MagicMock()
    page.evaluate = AsyncMock(side_effect=Exception("Execution context was destroyed"))
    page.url = "https://www.google.com/search?q=hello&udm=50"

    # URL changed mid-submit -> the query went through.
    assert asyncio.run(
        mgr._wait_for_input_cleared(page, "hello", timeout_ms=50, before_url="https://www.google.com/search?udm=50")
    ) is True
    # Same URL and still raising -> genuine failure.
    assert asyncio.run(mgr._wait_for_input_cleared(page, "hello", timeout_ms=50, before_url=page.url)) is False


def test_send_chat_message_surfaces_block_page_reason():
    from app.browser.manager import BrowserManager, PageSlot

    mgr = BrowserManager()
    page = MagicMock()
    page.evaluate = AsyncMock(
        side_effect=[
            {"ok": False, "reason": "no_input_box"},
            {"text": "Our systems have detected unusual traffic", "captcha": True, "url": "https://www.google.com/sorry"},
        ]
    )
    page.keyboard.press = AsyncMock()
    slot = PageSlot(slot_id=1, page=page)
    assert asyncio.run(mgr.send_chat_message(slot, "hello")) is False
    assert "CAPTCHA" in slot.last_send_error
    page.keyboard.press.assert_not_awaited()
