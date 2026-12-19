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

from app.browser import selectors as S
from app.browser.diagnostics import capture_failure_snapshot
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


class SubmitError(str):
    """Backward-compatible string error carrying structured HTTP metadata."""

    status_code: int
    code: str
    err_type: str
    retry_after: int | None

    def __new__(
        cls,
        message: str,
        status_code: int = 500,
        code: str = "backend_error",
        err_type: str = "server_error",
        retry_after: int | None = None,
    ):
        obj = super().__new__(cls, message)
        obj.status_code = status_code
        obj.code = code
        obj.err_type = err_type
        obj.retry_after = retry_after
        return obj


def _make_slot_queue() -> asyncio.Queue[dict]:
    return asyncio.Queue(maxsize=max(0, int(settings.max_queue_size)))


@dataclass
class PageSlot:
    """Represents a single browser tab/page in the warm pool."""

    slot_id: int
    page: Page
    queue: asyncio.Queue[dict] = field(default_factory=_make_slot_queue)
    busy: bool = False
    initialized: bool = False
    turn_counter: int = 0
    thread_id: str | None = None
    active_model: str | None = None
    event_epoch: int = 0
    last_used_at: float = field(default_factory=time.monotonic)
    last_submitted_query: str = ""
    last_send_error: str | None = None
    last_send_error_code: str | None = None

    def clear_queue(self, bump_epoch: bool = True) -> None:
        if bump_epoch:
            self.event_epoch += 1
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
        self._pending_opens = 0
        self._restart_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task] = set()
        self._reaper_task: asyncio.Task | None = None
        self._next_slot_id = 1
        self._consecutive_blocks = 0
        self._circuit_open_until = 0.0
        self.logged_in = False
        self.ready_event = asyncio.Event()
        self._metrics: dict[str, int] = {
            "requests_total": 0,
            "requests_ok": 0,
            "requests_failed": 0,
            "captcha_hits": 0,
            "crupload_fallback_hits": 0,
            "web_fallback_retries": 0,
            "restarts": 0,
            "queue_drops": 0,
            "threads_reaped": 0,
        }

    def record_metric(self, key: str, delta: int = 1) -> None:
        self._metrics[key] = self._metrics.get(key, 0) + delta

    def metrics(self) -> dict:
        now = time.monotonic()
        return {
            **self._metrics,
            "pool_size": len(self._pool),
            "pool_busy": sum(1 for s in self._pool if s.busy),
            "circuit_open": self._circuit_open_until > now,
            "circuit_retry_after": max(0, int(self._circuit_open_until - now)) if self._circuit_open_until > now else 0,
        }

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
        if slot is None or not isinstance(payload, dict):
            return
        ev_epoch = payload.get("epoch")
        if isinstance(ev_epoch, int) and ev_epoch != slot.event_epoch:
            return
        try:
            slot.queue.put_nowait(payload)
        except asyncio.QueueFull:
            # Drop the oldest buffered event so we retain the freshest stream state.
            try:
                slot.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self.record_metric("queue_drops")
            try:
                slot.queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def _sync_epoch(self, slot: PageSlot) -> None:
        try:
            await slot.page.evaluate("(e) => { window.__proxyReqEpoch = e; }", slot.event_epoch)
        except Exception:
            pass

    async def click_stop_if_visible(self, page: Page) -> None:
        """Best-effort click on Google AI Mode's Stop button when a client disconnects."""
        try:
            await page.evaluate(
                """() => {
                    const btn = Array.from(document.querySelectorAll(
                        "button[aria-label*='Stop'], [role='button'][aria-label*='Stop']"
                    )).find(el => el && el.offsetParent !== null && !el.disabled);
                    if (btn) btn.click();
                }"""
            )
        except Exception:
            pass

    def _context_alive(self) -> bool:
        if settings.skip_browser:
            return True
        if self.context is None:
            return False
        if self._xvfb_proc is not None and self._xvfb_proc.poll() is not None:
            return False
        try:
            _ = self.context.pages
            return True
        except Exception:
            return False

    async def _ensure_browser_alive(self) -> None:
        if settings.skip_browser or not settings.health_check_restart:
            return
        if self._context_alive():
            return
        async with self._restart_lock:
            if self._context_alive():
                return
            print("[WATCHDOG] Browser context or Xvfb appears dead; relaunching...")
            self.ready_event.clear()
            await self.stop()
            self.record_metric("restarts")
            await self.start()

    async def _reap_expired_threads_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(60.0)
                if settings.skip_browser:
                    continue
                pages_to_close: list[Page] = []
                now = time.monotonic()
                async with self._pool_cond:
                    for slot in list(self._pool):
                        if slot.busy or not slot.thread_id:
                            continue
                        if (now - slot.last_used_at) < settings.thread_ttl_seconds:
                            continue
                        if len(self._pool) > settings.max_warm_pages:
                            self._pool.remove(slot)
                            self._page_to_slot.pop(slot.page, None)
                            pages_to_close.append(slot.page)
                            self.record_metric("threads_reaped")
                        else:
                            slot.thread_id = None
                            slot.initialized = False
                            self.record_metric("threads_reaped")
                    if pages_to_close:
                        self._pool_cond.notify_all()
                for page in pages_to_close:
                    try:
                        if not page.is_closed():
                            await page.close()
                    except Exception:
                        pass
            except asyncio.CancelledError:
                return
            except Exception as exc:
                print(f"[REAPER] Error: {exc}")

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
            if self._reaper_task is None or self._reaper_task.done():
                self._reaper_task = asyncio.create_task(self._reap_expired_threads_loop())
            print("[READY] Primary page initialized and ready for requests.")

    async def stop(self) -> None:
        """Closes background tasks, browser context, Playwright, and Xvfb cleanly."""
        if self._reaper_task is not None and not self._reaper_task.done():
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except (asyncio.CancelledError, Exception):
                pass
        self._reaper_task = None

        pending_bg = [t for t in self._bg_tasks if not t.done()]
        for t in pending_bg:
            t.cancel()
        if pending_bg:
            await asyncio.gather(*pending_bg, return_exceptions=True)
        self._bg_tasks.clear()

        self._pool.clear()
        self._page_to_slot.clear()
        self._pending_opens = 0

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
            proc = self._xvfb_proc
            self._xvfb_proc = None
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            except Exception:
                pass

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

    async def _select_target_model(self, page: Page, model_name: str) -> bool:
        # "4 Hydrogen" is already Google AI Mode's default model; opening the popup menu
        # needlessly can interfere with subsequent file-upload menu clicks.
        if not model_name or model_name.strip() == "4 Hydrogen":
            return False
        try:
            plus_btns = page.locator(S.PLUS_MENU_BUTTON)
            total = await plus_btns.count()
            if not total:
                return False
            for idx in range(total):
                btn = plus_btns.nth(idx)
                if not await btn.is_visible():
                    continue
                await btn.click(timeout=3000)
                await asyncio.sleep(0.45)
                option = page.locator(S.MODEL_OPTION_TMPL.format(model=model_name)).first
                if await option.count() and await option.is_visible():
                    if await option.get_attribute("aria-checked") != "true":
                        await option.click(timeout=3000)
                        await asyncio.sleep(0.3)
                        return True
                # Dismiss the menu cleanly and wait for the Material backdrop to disappear.
                await page.mouse.click(10, 10)
                try:
                    await page.locator(S.MENU_BACKDROP).first.wait_for(
                        state="detached", timeout=2000
                    )
                except Exception:
                    pass
                await asyncio.sleep(0.4)
                return False
        except Exception as exc:
            print(f"[MODEL] Could not select model '{model_name}': {exc}")
        return False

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

    async def initialize_slot(self, slot: PageSlot, model_name: str | None = None) -> None:
        """Navigates a slot to Google AI Mode and selects the configured model.

        Reloads only as a fallback: if the first load lands off the AI Mode
        home page or the chat input never appears, reload once and re-wait.
        """
        target_model = (model_name or settings.target_model_name).strip()
        print(f"[PAGE #{slot.slot_id}] initialize: goto AI Mode home")
        await slot.page.goto(settings.google_ai_home_url, wait_until="domcontentloaded")
        if not self._is_ai_home_url(slot.page.url or "") or not await self._chat_input_visible(slot.page, timeout_ms=3000):
            print(f"[PAGE #{slot.slot_id}] initialize: no visible input or redirected (url={slot.page.url}), reloading")
            await slot.page.reload(wait_until="domcontentloaded")
            await self._chat_input_visible(slot.page, timeout_ms=3000)
        switched = await self._select_target_model(slot.page, target_model)
        if switched:
            await asyncio.sleep(0.5)
        slot.active_model = target_model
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
                if len(self._pool) + self._pending_opens < max(1, pool_cap):
                    self._pending_opens += 1
                    ctx = self.context
                    break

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

        # Open the new page outside _pool_cond so slow CDP tab creation doesn't stall pool ops.
        try:
            page = await ctx.new_page()
        except Exception:
            async with self._pool_cond:
                self._pending_opens = max(0, self._pending_opens - 1)
                self._pool_cond.notify_all()
            raise

        async with self._pool_cond:
            self._pending_opens = max(0, self._pending_opens - 1)
            if self.context is not ctx:
                # Context restarted while new_page() was in flight; discard stale tab.
                try:
                    if not page.is_closed():
                        await page.close()
                except Exception:
                    pass
                self._pool_cond.notify_all()
                raise RuntimeError("Browser context restarted while opening a new page.")
            slot = PageSlot(
                slot_id=self._next_slot_id,
                page=page,
                busy=True,
                thread_id=thread_id,
                last_used_at=time.monotonic(),
            )
            self._next_slot_id += 1
            self._pool.append(slot)
            self._page_to_slot[page] = slot
            print(f"[POOL] Opened new Page #{slot.slot_id} (pool size={len(self._pool)})")
            self._pool_cond.notify_all()
            return slot, False

    async def delete_thread(self, thread_id: str) -> bool:
        """Unpins and closes (if excess) any slot holding `thread_id`."""
        page_to_close: Page | None = None
        found = False
        async with self._pool_cond:
            for slot in list(self._pool):
                if slot.thread_id != thread_id:
                    continue
                found = True
                slot.thread_id = None
                slot.initialized = False
                if not slot.busy and len(self._pool) > settings.max_warm_pages:
                    self._pool.remove(slot)
                    self._page_to_slot.pop(slot.page, None)
                    page_to_close = slot.page
                self._pool_cond.notify_all()
                break
        if page_to_close is not None:
            try:
                if not page_to_close.is_closed():
                    await page_to_close.close()
            except Exception:
                pass
        return found

    async def release_slot(
        self,
        slot: PageSlot,
        reset_in_background: bool = False,
        keep_thread: bool = False,
    ) -> None:
        """Releases a slot, optionally preserving its pinned Google AI thread."""
        page_to_close: Page | None = None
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
                if slot in self._pool:
                    self._pool.remove(slot)
                self._page_to_slot.pop(slot.page, None)
                page_to_close = slot.page
                slot.busy = False
                self._pool_cond.notify_all()
            elif reset_in_background and not slot.page.is_closed():
                task = asyncio.create_task(self._reset_slot_bg(slot))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
                return
            else:
                slot.busy = False
                self._pool_cond.notify_all()
                return

        if page_to_close is not None:
            try:
                if not page_to_close.is_closed():
                    await page_to_close.close()
                print(f"[POOL] Closed excess idle Page #{slot.slot_id}")
            except Exception:
                pass

    async def _reset_slot_bg(self, slot: PageSlot) -> None:
        page_to_close: Page | None = None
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
                    if slot in self._pool:
                        self._pool.remove(slot)
                    self._page_to_slot.pop(slot.page, None)
                    page_to_close = slot.page
                self._pool_cond.notify_all()
        if page_to_close is not None:
            try:
                if not page_to_close.is_closed():
                    await page_to_close.close()
            except Exception:
                pass

    async def pool_status(self) -> dict:
        """Returns readiness and per-tab pool status."""
        alive = self._context_alive()
        if not settings.skip_browser and alive:
            self.logged_in = await self.check_logged_in()
        slots = [
            {
                "window_id": s.slot_id,
                "url": "" if s.page.is_closed() else s.page.url,
                "busy": s.busy,
                "initialized": s.initialized,
                "turns": s.turn_counter,
                "thread_id": s.thread_id,
                "model": s.active_model,
            }
            for s in self._pool
        ]
        return {
            "ready": self.ready_event.is_set() and alive,
            "browser_alive": alive,
            "logged_in": self.logged_in,
            "total": len(slots),
            "busy": sum(1 for s in slots if s["busy"]),
            "metrics": self.metrics(),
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
                page.locator(S.INPUT_BOX)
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

    def _classify_send_error(self, message: str | None) -> SubmitError:
        text = message or "Could not locate the Google AI chat input box."
        lower = text.lower()
        if "captcha" in lower or "unusual-traffic" in lower:
            self.record_metric("captcha_hits")
            self._consecutive_blocks += 1
            retry_after = None
            if self._consecutive_blocks >= max(1, settings.circuit_breaker_threshold):
                self._circuit_open_until = time.monotonic() + settings.circuit_breaker_cooldown
                retry_after = int(settings.circuit_breaker_cooldown)
            return SubmitError(text, status_code=429, code="rate_limit_captcha", err_type="rate_limit_error", retry_after=retry_after)
        if "consent" in lower:
            return SubmitError(text, status_code=503, code="consent_required", err_type="server_error")
        if "sign-in" in lower or "logged out" in lower:
            return SubmitError(text, status_code=502, code="auth_required", err_type="server_error")
        return SubmitError(text, status_code=502, code="send_failed", err_type="server_error")

    async def prepare_slot_and_submit(
        self,
        query: str,
        force_new: bool = False,
        files: list[Attachment] | None = None,
        thread_id: str | None = None,
        new_thread: bool = False,
        latest_query: str | None = None,
        model: str | None = None,
    ) -> tuple[PageSlot | None, str | None]:
        """Acquires a slot (reusing thread when valid), optionally attaches files, and submits."""
        from app.attachments.lens import attach_files_to_page, lens_upload_image
        from app.attachments.loader import Attachment

        self.record_metric("requests_total")
        now = time.monotonic()
        if self._circuit_open_until > now:
            retry_after = max(1, int(self._circuit_open_until - now))
            self.record_metric("requests_failed")
            return None, SubmitError(
                f"Temporarily paused after repeated Google CAPTCHA blocks; retry in {retry_after}s.",
                status_code=429,
                code="circuit_open",
                err_type="rate_limit_error",
                retry_after=retry_after,
            )

        slot: PageSlot | None = None
        try:
            await self._ensure_browser_alive()
            await asyncio.wait_for(self.ready_event.wait(), timeout=60.0)
            slot, is_continuation = await self.acquire_slot(thread_id=thread_id, new_thread=new_thread)
            active_query = (latest_query or query) if is_continuation else query
            file_list = list(files or [])
            requested_model = (model or "").strip() or None

            current_url = slot.page.url or ""
            model_mismatch = (
                requested_model is not None
                and slot.active_model is not None
                and slot.active_model != requested_model
            )
            if not is_continuation and (model_mismatch or not await self._is_clean_home_slot(slot)):
                if force_new or model_mismatch or not slot.initialized or "google.com/search" not in current_url:
                    await self.initialize_slot(slot, model_name=requested_model)

            slot.clear_queue()
            await self._sync_epoch(slot)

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
                    self._consecutive_blocks = 0
                    return slot, None
                print(f"[PAGE #{slot.slot_id}] Auto context.txt attach failed ({attach_err}); falling back to chunking.")
                # Reset even on continuation so a stuck context.txt draft doesn't pollute the fallback.
                if is_continuation:
                    active_query = query
                    is_continuation = False
                await self.initialize_slot(slot, model_name=requested_model)
                slot.clear_queue()
                await self._sync_epoch(slot)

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
                    slot.clear_queue()
                    await self._sync_epoch(slot)
                    await self.submit_via_search_url(slot, first_query, vsrid, new_gsid)
                    if len(chunks) == 1:
                        self._consecutive_blocks = 0
                        return slot, None
                except Exception as exc:
                    self.record_metric("crupload_fallback_hits")
                    print(f"[PAGE #{slot.slot_id}] Direct crupload failed ({exc}); falling back to file chooser.")
                    try:
                        await self.initialize_slot(slot, model_name=requested_model)
                        slot.clear_queue()
                        await self._sync_epoch(slot)
                    except Exception:
                        pass
                    if file_list:
                        attach_err = await attach_files_to_page(slot.page, file_list)
                        if attach_err:
                            await self.release_slot(slot)
                            self.record_metric("requests_failed")
                            return None, SubmitError(attach_err, status_code=502, code="attach_failed")
                    if not await self.send_chat_message(slot, first_query):
                        err_obj = self._classify_send_error(slot.last_send_error)
                        await capture_failure_snapshot(
                            slot.page, err_obj.code, slot_id=slot.slot_id, extra={"detail": str(err_obj)}
                        )
                        await self.release_slot(slot)
                        self.record_metric("requests_failed")
                        return None, err_obj
            else:
                if file_list:
                    attach_err = await attach_files_to_page(slot.page, file_list)
                    if attach_err:
                        await self.release_slot(slot)
                        self.record_metric("requests_failed")
                        return None, SubmitError(attach_err, status_code=502, code="attach_failed")

                if not await self.send_chat_message(slot, first_query):
                    if is_continuation:
                        # Follow-up tab went stale; reset to fresh page and replay full query.
                        slot.thread_id = thread_id
                        await self.initialize_slot(slot, model_name=requested_model)
                        slot.clear_queue()
                        await self._sync_epoch(slot)
                        chunks = split_query_chunks(query, settings.max_turn_chars)
                        first_query = chunks[0]
                    else:
                        await self.initialize_slot(slot, model_name=requested_model)
                        slot.clear_queue()
                        await self._sync_epoch(slot)
                    if file_list:
                        attach_err = await attach_files_to_page(slot.page, file_list)
                        if attach_err:
                            await self.release_slot(slot)
                            self.record_metric("requests_failed")
                            return None, SubmitError(attach_err, status_code=502, code="attach_failed")
                    if not await self.send_chat_message(slot, first_query):
                        err_obj = self._classify_send_error(slot.last_send_error)
                        await capture_failure_snapshot(
                            slot.page, err_obj.code, slot_id=slot.slot_id, extra={"detail": str(err_obj)}
                        )
                        await self.release_slot(slot)
                        self.record_metric("requests_failed")
                        return None, err_obj

            for chunk in chunks[1:]:
                last_ev = None
                for chunk_attempt in range(2):
                    last_ev = None
                    async for ev in stream_slot_events(slot):
                        last_ev = ev
                        if ev.get("done"):
                            break
                    text = (last_ev or {}).get("full_text") or ""
                    if (
                        chunk_attempt == 0
                        and last_ev
                        and last_ev.get("status") == "success"
                        and text.strip().startswith("It looks like there's no response available for this search")
                        and slot.last_submitted_query.strip()
                    ):
                        slot.clear_queue()
                        await self._sync_epoch(slot)
                        await asyncio.sleep(0.5)
                        if await self.send_chat_message(slot, slot.last_submitted_query):
                            continue
                    break
                if not last_ev or last_ev.get("status") != "success":
                    await self.release_slot(slot)
                    self.record_metric("requests_failed")
                    return None, SubmitError(
                        (last_ev or {}).get("message") or "Intermediate chunk failed.",
                        status_code=504,
                        code="chunk_timeout",
                    )
                slot.clear_queue()
                await self._sync_epoch(slot)
                sent_ok = await self.send_chat_message(slot, chunk)
                if not sent_ok:
                    await asyncio.sleep(0.6)
                    sent_ok = await self.send_chat_message(slot, chunk)
                if not sent_ok:
                    err_obj = self._classify_send_error(
                        slot.last_send_error or "Could not locate the Google AI follow-up input box."
                    )
                    await self.release_slot(slot)
                    self.record_metric("requests_failed")
                    return None, err_obj

            self._consecutive_blocks = 0
            return slot, None
        except TimeoutError as exc:
            if slot is not None:
                await self.release_slot(slot)
            self.record_metric("requests_failed")
            return None, SubmitError(str(exc), status_code=503, code="pool_timeout")
        except Exception as exc:
            if slot is not None:
                await self.release_slot(slot)
            self.record_metric("requests_failed")
            return None, SubmitError(str(exc), status_code=503, code="browser_unhealthy")


browser_manager = BrowserManager()
