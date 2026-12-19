"""Stealth Patchright browser lifecycle and concurrent warm page-slot pool."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from patchright.async_api import BrowserContext, Page, Playwright, async_playwright

from app.browser.interceptor import INTERCEPTOR_JS, SEND_CHAT_MESSAGE_JS, stream_slot_events
from app.config import settings

# Mirrors findInputBox() in SEND_CHAT_MESSAGE_JS: any visible match counts
# (the send path filters to visible elements before taking the last one;
# a naive locator.last can be a hidden element and never become visible).
CHAT_INPUT_VISIBLE_JS = """
() => {
    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 10 && rect.height > 10 && el.offsetParent !== null;
    };
    return Array.from(document.querySelectorAll(
        ".ITIRGe, textarea, [role='textbox'], div[contenteditable='true']"
    )).some(isVisible);
}
"""

# Value of the last visible chat input box ("" if none / cleared).
CHAT_BOX_VALUE_JS = """
() => {
    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 10 && rect.height > 10 && el.offsetParent !== null;
    };
    const els = Array.from(document.querySelectorAll(
        ".ITIRGe, textarea, [role='textbox'], div[contenteditable='true']"
    )).filter(isVisible);
    if (!els.length) return "";
    const b = els[els.length - 1];
    return ((b.value !== undefined ? b.value : b.innerText) || "").trim();
}
"""


def split_query_chunks(query: str, max_chars: int) -> list[str]:
    """Splits prompts exceeding `max_chars` into multi-turn chunks under Google's 8 KiB URL/input cap."""
    if max_chars <= 0 or len(query) <= max_chars:
        return [query]

    raw_chunks: list[str] = []
    pos = 0
    n_total = len(query)
    while pos < n_total:
        end = min(pos + max_chars, n_total)
        if end < n_total:
            # Prefer breaking at a newline or space in the last 20% of the chunk.
            floor = pos + int(max_chars * 0.8)
            split_at = max(query.rfind("\n", floor, end), query.rfind(" ", floor, end))
            if split_at > floor:
                end = split_at + 1
        raw_chunks.append(query[pos:end])
        pos = end

    total = len(raw_chunks)
    if total == 1:
        return raw_chunks

    wrapped: list[str] = []
    for idx, chunk in enumerate(raw_chunks, 1):
        if idx < total:
            wrapped.append(
                f"[Part {idx}/{total} — read and remember this, reply ONLY with OK until the final part]\n\n{chunk}"
            )
        else:
            wrapped.append(
                f"[Part {idx}/{total} — final part, now answer the full request using all parts above]\n\n{chunk}"
            )
    return wrapped

if TYPE_CHECKING:
    from app.attachments.loader import Attachment


@dataclass
class PageSlot:
    """Represents a single browser tab/page in the warm pool."""

    slot_id: int
    page: Page
    queue: asyncio.Queue[dict] = field(default_factory=asyncio.Queue)
    busy: bool = False
    initialized: bool = False
    turn_counter: int = 0
    thread_id: str | None = None
    last_used_at: float = field(default_factory=time.monotonic)
    last_submitted_query: str = ""
    last_send_error: str | None = None

    def clear_queue(self) -> None:
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break


class BrowserManager:
    """Manages a persistent stealth Chrome context and a pool of concurrent pages."""

    def __init__(self) -> None:
        self._pw: Playwright | None = None
        self.context: BrowserContext | None = None
        self._xvfb_proc: subprocess.Popen | None = None
        self._pool: list[PageSlot] = []
        self._page_to_slot: dict[Page, PageSlot] = {}
        self._pool_cond = asyncio.Condition()
        self._bg_tasks: set[asyncio.Task] = set()
        self._next_slot_id = 1
        self.logged_in = False
        self.ready_event = asyncio.Event()

    def _ensure_xvfb(self) -> None:
        if sys.platform == "win32" or settings.headless:
            return
        display = os.environ.get("DISPLAY") or settings.xvfb_display
        os.environ["DISPLAY"] = display
        try:
            subprocess.check_call(
                ["xdpyinfo", "-display", display],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            print(f"[XVFB] Starting Xvfb on display {display}...")
            self._xvfb_proc = subprocess.Popen(
                ["Xvfb", display, "-screen", "0", "1920x1080x24", "-ac"]
            )

    @staticmethod
    def _clean_profile_locks(profile_dir: os.PathLike) -> None:
        for lock in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            try:
                os.remove(os.path.join(profile_dir, lock))
            except OSError:
                pass

    def _on_folif_event(self, source: dict, payload: dict) -> None:
        page = source.get("page")
        slot = self._page_to_slot.get(page)
        if slot is not None and isinstance(payload, dict):
            slot.queue.put_nowait(payload)

    async def start(self) -> None:
        """Launches the stealth Chrome persistent context and warms the primary page."""
        if settings.skip_browser:
            self.ready_event.set()
            return

        self._ensure_xvfb()
        profile_dir = settings.chrome_profile_dir.resolve()
        profile_dir.mkdir(parents=True, exist_ok=True)
        self._clean_profile_locks(profile_dir)

        args = [
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
        ]
        if sys.platform != "win32":
            args.extend(["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])

        launch_kwargs: dict = {
            "user_data_dir": str(profile_dir),
            "headless": settings.headless,
            "viewport": {"width": 1200, "height": 900},
            "args": args,
        }
        if settings.chrome_bin:
            launch_kwargs["executable_path"] = settings.chrome_bin
        else:
            launch_kwargs["channel"] = settings.chrome_channel

        print(f"[CHROME] Launching Patchright persistent Chrome ({profile_dir})...")
        self._pw = await async_playwright().start()
        self.context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)

        await self.context.expose_binding("__proxyFolifEvent", self._on_folif_event)
        await self.context.add_init_script(INTERCEPTOR_JS)

        primary_page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        primary_slot = PageSlot(slot_id=self._next_slot_id, page=primary_page, busy=True)
        self._next_slot_id += 1
        self._pool.append(primary_slot)
        self._page_to_slot[primary_page] = primary_slot

        try:
            self.logged_in = await self.check_logged_in(primary_page)
            if self.logged_in:
                print("[LOGIN] Existing Google session is active.")
            else:
                print("[LOGIN] Not signed into Google. Sign in once via x11vnc/noVNC or copy chrome_profile.")
            await self.initialize_slot(primary_slot)
        finally:
            primary_slot.busy = False
            self.ready_event.set()
            print("[READY] Primary page initialized and ready for requests.")

    async def stop(self) -> None:
        """Closes the browser context, Playwright, and Xvfb cleanly."""
        if self.context is not None:
            try:
                await self.context.close()
            except Exception:
                pass
            self.context = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
        if self._xvfb_proc is not None:
            try:
                self._xvfb_proc.terminate()
            except Exception:
                pass
            self._xvfb_proc = None

    async def check_logged_in(self, page: Page | None = None) -> bool:
        """Checks whether the persistent profile has an active Google session."""
        if not self.context:
            return False
        try:
            cookies = {c["name"] for c in await self.context.cookies("https://www.google.com")}
            if "SID" in cookies and "SSID" in cookies:
                return True
            if page is not None and not page.is_closed():
                return bool(
                    await page.evaluate(
                        """() => Array.from(document.querySelectorAll(
                            "a[aria-label*='Google Account:'], a[href*='SignOutOptions']"
                        )).some(el => el.offsetParent !== null)"""
                    )
                )
        except Exception:
            pass
        return False

    async def _select_target_model(self, page: Page, model_name: str) -> None:
        # "4 Hydrogen" is already Google AI Mode's default model; opening the popup menu
        # needlessly can interfere with subsequent file-upload menu clicks.
        if not model_name or model_name.strip() == "4 Hydrogen":
            return
        try:
            plus_btns = page.locator("button[aria-label*='dd files,'], [aria-label*='dd files,']")
            total = await plus_btns.count()
            if not total:
                return
            for idx in range(total):
                btn = plus_btns.nth(idx)
                if not await btn.is_visible():
                    continue
                await btn.click(timeout=3000)
                await asyncio.sleep(0.45)
                option = page.locator(
                    f"[role='menuitemradio'][aria-label='{model_name}'], "
                    f"[role='menuitemradio'][aria-label^='{model_name}']"
                ).first
                if await option.count() and await option.is_visible():
                    if await option.get_attribute("aria-checked") != "true":
                        await option.click(timeout=3000)
                        await asyncio.sleep(0.3)
                        return
                # Dismiss the menu cleanly and wait for the Material backdrop to disappear.
                await page.mouse.click(10, 10)
                try:
                    await page.locator("div.o8Wipc[role='presentation']").first.wait_for(
                        state="detached", timeout=2000
                    )
                except Exception:
                    pass
                await asyncio.sleep(0.4)
                return
        except Exception as exc:
            print(f"[MODEL] Could not select model '{model_name}': {exc}")

    @staticmethod
    def _is_ai_home_url(url: str) -> bool:
        """True if `url` is the AI Mode home page (udm=50, no query `q`)."""
        if not url or "google.com/search" not in url:
            return False
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        except Exception:
            return False
        return qs.get("udm") == ["50"] and not qs.get("q")

    async def _chat_input_visible(self, page: Page, timeout_ms: int = 3000) -> bool:
        """Polls until any visible chat input box appears or `timeout_ms` elapses."""
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            try:
                if await page.evaluate(CHAT_INPUT_VISIBLE_JS):
                    return True
            except Exception:
                pass
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.2)

    async def _is_clean_home_slot(self, slot: PageSlot) -> bool:
        """True if the slot is already freshly initialized at the AI Mode home
        page with a visible input box, so re-initializing would be a no-op reset."""
        try:
            if slot.page.is_closed() or not slot.initialized or slot.turn_counter != 0:
                return False
            if not self._is_ai_home_url(slot.page.url or ""):
                return False
            return await self._chat_input_visible(slot.page, timeout_ms=2000)
        except Exception:
            return False

    async def initialize_slot(self, slot: PageSlot) -> None:
        """Navigates a slot to Google AI Mode and selects the configured model.

        Reloads only as a fallback: if the first load lands off the AI Mode
        home page or the chat input never appears, reload once and re-wait.
        """
        print(f"[PAGE #{slot.slot_id}] initialize: goto AI Mode home")
        await slot.page.goto(settings.google_ai_home_url, wait_until="domcontentloaded")
        if not self._is_ai_home_url(slot.page.url or "") or not await self._chat_input_visible(slot.page, timeout_ms=3000):
            print(f"[PAGE #{slot.slot_id}] initialize: no visible input or redirected (url={slot.page.url}), reloading")
            await slot.page.reload(wait_until="domcontentloaded")
            await self._chat_input_visible(slot.page, timeout_ms=3000)
        await self._select_target_model(slot.page, settings.target_model_name)
        await asyncio.sleep(0.5)
        slot.turn_counter = 0
        slot.initialized = True

    @staticmethod
    def _is_thread_slot_reusable(slot: PageSlot, now: float) -> bool:
        if slot.page.is_closed() or not slot.initialized:
            return False
        if slot.turn_counter >= settings.max_thread_turns:
            return False
        if (now - slot.last_used_at) >= settings.thread_ttl_seconds:
            return False
        return "google.com/search" in (slot.page.url or "")

    async def acquire_slot(
        self, thread_id: str | None = None, new_thread: bool = False
    ) -> tuple[PageSlot, bool]:
        """Acquires an idle page slot (or pinned thread slot) and returns `(slot, is_continuation)`."""
        assert self.context is not None, "Browser context is not initialized."
        deadline = time.monotonic() + max(30.0, settings.max_wait)
        async with self._pool_cond:
            while True:
                now = time.monotonic()
                for dead in [s for s in self._pool if s.page.is_closed() and not s.busy]:
                    self._pool.remove(dead)
                    self._page_to_slot.pop(dead.page, None)

                if thread_id:
                    for existing in self._pool:
                        if existing.thread_id != thread_id:
                            continue
                        if new_thread:
                            existing.thread_id = None
                            if not existing.busy:
                                existing.initialized = False
                            break
                        if not existing.busy:
                            if self._is_thread_slot_reusable(existing, now):
                                existing.busy = True
                                existing.last_used_at = now
                                return existing, True
                            existing.thread_id = None
                            existing.initialized = False
                            break
                        # Same thread is currently in-flight; wait for it to finish.
                        remaining = deadline - now
                        if remaining <= 0:
                            raise TimeoutError(f"Timed out waiting for busy thread '{thread_id}'.")
                        await asyncio.wait_for(self._pool_cond.wait(), timeout=remaining)
                        break
                    else:
                        existing = None

                    if existing is not None and new_thread and not existing.busy:
                        existing.busy = True
                        existing.thread_id = thread_id
                        existing.last_used_at = now
                        return existing, False
                    if existing is not None and existing.busy:
                        continue

                idle_unpinned = [s for s in self._pool if not s.busy and s.thread_id is None]
                if idle_unpinned:
                    slot = idle_unpinned[0]
                    slot.busy = True
                    slot.thread_id = thread_id
                    slot.last_used_at = now
                    return slot, False

                pool_cap = settings.max_thread_pages if thread_id else settings.max_warm_pages
                if len(self._pool) < max(1, pool_cap):
                    page = await self.context.new_page()
                    slot = PageSlot(
                        slot_id=self._next_slot_id,
                        page=page,
                        busy=True,
                        thread_id=thread_id,
                        last_used_at=now,
                    )
                    self._next_slot_id += 1
                    self._pool.append(slot)
                    self._page_to_slot[page] = slot
                    print(f"[POOL] Opened new Page #{slot.slot_id} (pool size={len(self._pool)})")
                    return slot, False

                idle_all = [s for s in self._pool if not s.busy]
                if idle_all:
                    victim = min(idle_all, key=lambda s: s.last_used_at)
                    if victim.thread_id:
                        print(f"[POOL] Evicting LRU thread '{victim.thread_id}' on Page #{victim.slot_id}")
                    victim.busy = True
                    victim.thread_id = thread_id
                    victim.initialized = False
                    victim.last_used_at = now
                    return victim, False

                remaining = deadline - now
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for an available browser page slot.")
                await asyncio.wait_for(self._pool_cond.wait(), timeout=remaining)

    async def release_slot(
        self,
        slot: PageSlot,
        reset_in_background: bool = False,
        keep_thread: bool = False,
    ) -> None:
        """Releases a slot, optionally preserving its pinned Google AI thread."""
        async with self._pool_cond:
            slot.last_used_at = time.monotonic()
            if (
                keep_thread
                and slot.thread_id
                and not slot.page.is_closed()
                and slot.turn_counter < settings.max_thread_turns
            ):
                slot.busy = False
                self._pool_cond.notify_all()
                return

            slot.thread_id = None
            idle_unpinned = [s for s in self._pool if not s.busy and s.thread_id is None]
            if len(self._pool) > settings.max_warm_pages and len(idle_unpinned) >= 1:
                try:
                    if not slot.page.is_closed():
                        await slot.page.close()
                    self._pool.remove(slot)
                    self._page_to_slot.pop(slot.page, None)
                    print(f"[POOL] Closed excess idle Page #{slot.slot_id}")
                    self._pool_cond.notify_all()
                    return
                except Exception:
                    pass

            if reset_in_background and not slot.page.is_closed():
                task = asyncio.create_task(self._reset_slot_bg(slot))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            else:
                slot.busy = False
                self._pool_cond.notify_all()

    async def _reset_slot_bg(self, slot: PageSlot) -> None:
        try:
            await self.initialize_slot(slot)
        except Exception:
            slot.initialized = False
        finally:
            async with self._pool_cond:
                slot.busy = False
                slot.last_used_at = time.monotonic()
                idle_unpinned = [s for s in self._pool if not s.busy and s.thread_id is None]
                if len(self._pool) > settings.max_warm_pages and len(idle_unpinned) > 1:
                    try:
                        if not slot.page.is_closed():
                            await slot.page.close()
                        self._pool.remove(slot)
                        self._page_to_slot.pop(slot.page, None)
                    except Exception:
                        pass
                self._pool_cond.notify_all()

    async def pool_status(self) -> dict:
        """Returns readiness and per-tab pool status."""
        if not settings.skip_browser and self.context is not None:
            self.logged_in = await self.check_logged_in()
        slots = [
            {
                "window_id": s.slot_id,
                "url": "" if s.page.is_closed() else s.page.url,
                "busy": s.busy,
                "initialized": s.initialized,
                "turns": s.turn_counter,
                "thread_id": s.thread_id,
            }
            for s in self._pool
        ]
        return {
            "ready": self.ready_event.is_set(),
            "logged_in": self.logged_in,
            "total": len(slots),
            "busy": sum(1 for s in slots if s["busy"]),
            "slots": slots,
        }

    async def _wait_for_input_cleared(
        self, page: Page, submitted: str, timeout_ms: int = 3000, before_url: str | None = None
    ) -> bool:
        """Polls until the chat box no longer holds `submitted` (i.e. the
        composer cleared after a send) or `timeout_ms` elapses.

        A navigation mid-submit tears down the execution context and makes
        `evaluate` raise; if the URL changed we treat that as a successful send
        instead of a failure (the answer page is already loading).
        """
        target = (submitted or "").strip()
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            try:
                value = await page.evaluate(CHAT_BOX_VALUE_JS)
                if value != target:
                    return True
            except Exception:
                if before_url is not None and (page.url or "") != before_url:
                    return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.2)

    BLOCK_PAGE_JS = """
    () => {
        const text = document.body ? document.body.innerText.slice(0, 3000) : "";
        return {
            text,
            captcha: !!document.querySelector(
                "iframe[src*='recaptcha'], iframe[src*='captcha'], form#captcha-form, textarea#g-recaptcha-response"
            ),
            url: location.href,
        };
    }
    """

    async def _describe_send_block(self, page: Page) -> str | None:
        """Returns a human-readable reason when the page is blocked (CAPTCHA/consent)."""
        try:
            info = await page.evaluate(self.BLOCK_PAGE_JS) or {}
        except Exception:
            return None
        text = (info.get("text") or "").lower()
        url = info.get("url") or ""
        if info.get("captcha") or "unusual traffic" in text:
            print(f"[SEND] Blocked by CAPTCHA/unusual-traffic page: {url}")
            return "Google is showing a CAPTCHA/unusual-traffic challenge; the query was not submitted."
        if "before you continue" in text or "consent.google.com" in url:
            print(f"[SEND] Blocked by consent page: {url}")
            return "Google is showing a consent page; accept it once in the browser profile."
        return None

    async def _retype_with_keyboard(self, page: Page, message: str) -> bool:
        """Fallback for an unhydrated composer: clear and retype with real key events.

        Real keystrokes always update React state, unlike DOM-level insertion.
        """
        if len(message) > 1200:
            return False
        try:
            box = (
                page.locator(".ITIRGe, textarea, [role='textbox'], div[contenteditable='true']")
                .filter(visible=True)
                .last
            )
            if await box.count() == 0:
                return False
            await box.click(timeout=2000)
            await page.keyboard.press("ControlOrMeta+A")
            await page.keyboard.press("Backspace")
            await page.keyboard.type(message, delay=5)
            await page.keyboard.press("Enter")
            return await self._wait_for_input_cleared(page, message, timeout_ms=3000)
        except Exception as exc:
            print(f"[SEND] Keyboard retype fallback failed: {exc}")
            return False

    async def send_chat_message(self, slot: PageSlot, message: str) -> bool:
        """Types and submits a prompt into the Google AI search input box.

        Submission is verified, not assumed: the JS send path reports
        `sent` only once the box actually cleared, and otherwise we press
        a real Enter key and re-check the box value before returning.
        """
        slot.last_submitted_query = message
        slot.last_send_error = None
        before_url = slot.page.url or ""
        try:
            res = await slot.page.evaluate(SEND_CHAT_MESSAGE_JS, message) or {}
        except Exception as exc:
            print(f"[PAGE #{slot.slot_id}] Submit failed: {exc}")
            slot.last_send_error = f"Chat submit evaluation failed: {exc}"
            return False
        if res.get("sent"):
            return bool(res.get("ok"))
        reason = res.get("reason")
        if reason == "send_button_disabled":
            # Composer visible but React never registered the text; real key
            # events are the reliable way to hydrate it.
            print(f"[PAGE #{slot.slot_id}] send_chat_message: composer not hydrated, retyping via keyboard")
            if await self._retype_with_keyboard(slot.page, message):
                return True
        if reason == "input_disabled":
            slot.last_send_error = await self._describe_send_block(slot.page) or (
                "Google AI chat input box is disabled (sign-in or consent may be required)."
            )
            print(f"[PAGE #{slot.slot_id}] send_chat_message failed: input_disabled url={res.get('url')}")
            return False
        if reason in ("no_input_box", "lost_input_box"):
            print(f"[PAGE #{slot.slot_id}] send_chat_message failed: {reason}")
            slot.last_send_error = await self._describe_send_block(slot.page) or (
                "Could not locate the Google AI chat input box."
            )
            return False
        print(f"[PAGE #{slot.slot_id}] send_chat_message unconfirmed: {res}")
        for attempt in range(2):
            if attempt > 0:
                await asyncio.sleep(0.5)
            try:
                await slot.page.keyboard.press("Enter")
            except Exception:
                pass
            if await self._wait_for_input_cleared(
                slot.page, message, timeout_ms=1500 if attempt == 0 else 2000, before_url=before_url
            ):
                return True
        print(f"[PAGE #{slot.slot_id}] send_chat_message: Enter did not clear box, retyping via keyboard")
        if await self._retype_with_keyboard(slot.page, message):
            return True
        print(f"[PAGE #{slot.slot_id}] send_chat_message failed: input box did not clear after Enter")
        slot.last_send_error = await self._describe_send_block(slot.page) or (
            "Google AI chat input box did not submit after Enter."
        )
        return False

    async def submit_via_search_url(
        self, slot: PageSlot, query: str, vsrid: str, gsessionid: str
    ) -> None:
        """Loads AI Mode with a Lens-uploaded image encoded in the URL."""
        slot.last_submitted_query = query
        params: dict[str, str | int] = {
            "udm": 50,
            "q": query,
            "vsrid": vsrid,
            "gsessionid": gsessionid,
            "lns_mode": "cvst",
            "vit": "img",
            "csuir": 1,
        }
        if settings.lens_model_arv is not None:
            params["arv"] = settings.lens_model_arv
        url = "https://www.google.com/search?" + urllib.parse.urlencode(params)
        await slot.page.goto(url, wait_until="domcontentloaded")
        slot.initialized = True

    async def prepare_slot_and_submit(
        self,
        query: str,
        force_new: bool = False,
        files: list[Attachment] | None = None,
        thread_id: str | None = None,
        new_thread: bool = False,
        latest_query: str | None = None,
    ) -> tuple[PageSlot | None, str | None]:
        """Acquires a slot (reusing thread when valid), optionally attaches files, and submits."""
        from app.attachments.lens import attach_files_to_page, lens_upload_image
        from app.attachments.loader import Attachment

        slot: PageSlot | None = None
        try:
            await asyncio.wait_for(self.ready_event.wait(), timeout=60.0)
            slot, is_continuation = await self.acquire_slot(thread_id=thread_id, new_thread=new_thread)
            active_query = (latest_query or query) if is_continuation else query
            file_list = list(files or [])

            current_url = slot.page.url or ""
            if not is_continuation and not await self._is_clean_home_slot(slot):
                if force_new or not slot.initialized or "google.com/search" not in current_url:
                    await self.initialize_slot(slot)

            slot.clear_queue()

            # For oversized prompts, upload full context as `context.txt` first.
            if (
                settings.auto_attach_long_prompt
                and len(active_query) > settings.max_turn_chars
                and len(file_list) < settings.max_attachments
            ):
                ctx_att = Attachment(name="context.txt", mime="text/plain", data=active_query.encode("utf-8"))
                first_line = next((ln.strip() for ln in active_query.splitlines() if ln.strip()), "")
                topic_hint = f"\n\nSummary: {first_line[:300]}" if first_line else ""
                short_query = (
                    "Read the attached context.txt file completely—it contains the full request and context—and respond thoroughly."
                    f"{topic_hint}"
                )
                attach_err = await attach_files_to_page(slot.page, [*file_list, ctx_att])
                if attach_err is None and await self.send_chat_message(slot, short_query):
                    return slot, None
                print(f"[PAGE #{slot.slot_id}] Auto context.txt attach failed ({attach_err}); falling back to chunking.")
                if not is_continuation:
                    await self.initialize_slot(slot)
                    slot.clear_queue()

            chunks = split_query_chunks(active_query, settings.max_turn_chars)
            first_query = chunks[0]

            if (
                not is_continuation
                and settings.lens_direct_upload
                and file_list
                and len(file_list) == 1
                and file_list[0].mime.startswith("image/")
                and len(urllib.parse.urlencode({"q": first_query})) <= 7800
            ):
                try:
                    vsrid, new_gsid = await lens_upload_image(slot.page, file_list[0])
                    await self.submit_via_search_url(slot, first_query, vsrid, new_gsid)
                    if len(chunks) == 1:
                        return slot, None
                except Exception as exc:
                    print(f"[PAGE #{slot.slot_id}] Direct crupload failed ({exc}); falling back to file chooser.")
                    if file_list:
                        attach_err = await attach_files_to_page(slot.page, file_list)
                        if attach_err:
                            await self.release_slot(slot)
                            return None, attach_err
                    if not await self.send_chat_message(slot, first_query):
                        err_msg = slot.last_send_error or "Could not locate the Google AI chat input box."
                        await self.release_slot(slot)
                        return None, err_msg
            else:
                if file_list:
                    attach_err = await attach_files_to_page(slot.page, file_list)
                    if attach_err:
                        await self.release_slot(slot)
                        return None, attach_err

                if not await self.send_chat_message(slot, first_query):
                    if is_continuation:
                        # Follow-up tab went stale; reset to fresh page and replay full query.
                        slot.thread_id = thread_id
                        await self.initialize_slot(slot)
                        slot.clear_queue()
                        chunks = split_query_chunks(query, settings.max_turn_chars)
                        first_query = chunks[0]
                    else:
                        await self.initialize_slot(slot)
                        slot.clear_queue()
                    if file_list:
                        attach_err = await attach_files_to_page(slot.page, file_list)
                        if attach_err:
                            await self.release_slot(slot)
                            return None, attach_err
                    if not await self.send_chat_message(slot, first_query):
                        err_msg = slot.last_send_error or "Could not locate the Google AI chat input box."
                        await self.release_slot(slot)
                        return None, err_msg

            for chunk in chunks[1:]:
                last_ev = None
                async for ev in stream_slot_events(slot):
                    last_ev = ev
                    if ev.get("done"):
                        break
                if not last_ev or last_ev.get("status") != "success":
                    await self.release_slot(slot)
                    return None, (last_ev or {}).get("message") or "Intermediate chunk failed."
                slot.clear_queue()
                if not await self.send_chat_message(slot, chunk):
                    await self.release_slot(slot)
                    return None, "Could not locate the Google AI follow-up input box."

            return slot, None
        except Exception as exc:
            if slot is not None:
                await self.release_slot(slot)
            return None, str(exc)


browser_manager = BrowserManager()
