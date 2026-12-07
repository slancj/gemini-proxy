"""Stealth Patchright browser lifecycle and concurrent warm page-slot pool."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from patchright.async_api import BrowserContext, Page, Playwright, async_playwright

from app.browser.interceptor import INTERCEPTOR_JS, SEND_CHAT_MESSAGE_JS, stream_slot_events
from app.config import settings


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
        self._pool_lock = asyncio.Lock()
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
        try:
            await page.evaluate(
                """(targetModel) => {
                    document.querySelectorAll('*').forEach(el => {
                        const lbl = el.getAttribute('aria-label');
                        if (lbl && lbl.includes('dd files,')) el.click();
                    });
                    setTimeout(() => {
                        const option = document.querySelector(`[aria-label='${targetModel}']`);
                        if (option) option.click();
                    }, 500);
                }""",
                model_name,
            )
            await asyncio.sleep(0.85)
        except Exception as exc:
            print(f"[MODEL] Could not select model '{model_name}': {exc}")

    async def initialize_slot(self, slot: PageSlot) -> None:
        """Navigates a slot to Google AI Mode and selects the configured model."""
        await slot.page.goto(settings.google_ai_home_url, wait_until="domcontentloaded")
        await asyncio.sleep(0.5)
        await slot.page.reload(wait_until="domcontentloaded")
        await asyncio.sleep(0.8)
        await self._select_target_model(slot.page, settings.target_model_name)
        slot.turn_counter = 0
        slot.initialized = True

    async def acquire_slot(self) -> PageSlot:
        """Acquires an idle warm page or opens a new tab in the persistent context."""
        assert self.context is not None, "Browser context is not initialized."
        async with self._pool_lock:
            for dead in [s for s in self._pool if s.page.is_closed() and not s.busy]:
                self._pool.remove(dead)
                self._page_to_slot.pop(dead.page, None)

            for slot in self._pool:
                if not slot.busy:
                    slot.busy = True
                    return slot

            page = await self.context.new_page()
            slot = PageSlot(slot_id=self._next_slot_id, page=page, busy=True)
            self._next_slot_id += 1
            self._pool.append(slot)
            self._page_to_slot[page] = slot
            print(f"[POOL] Opened new Page #{slot.slot_id} (pool size={len(self._pool)})")
            return slot

    async def release_slot(self, slot: PageSlot, reset_in_background: bool = False) -> None:
        """Marks a slot idle (optionally resetting it in the background) and trims excess tabs."""
        async with self._pool_lock:
            idle = [s for s in self._pool if not s.busy]
            if len(self._pool) > settings.max_warm_pages and len(idle) >= 1:
                try:
                    if not slot.page.is_closed():
                        await slot.page.close()
                    self._pool.remove(slot)
                    self._page_to_slot.pop(slot.page, None)
                    print(f"[POOL] Closed excess idle Page #{slot.slot_id}")
                    return
                except Exception:
                    pass

            if reset_in_background and not slot.page.is_closed():
                task = asyncio.create_task(self._reset_slot_bg(slot))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            else:
                slot.busy = False

    async def _reset_slot_bg(self, slot: PageSlot) -> None:
        try:
            await self.initialize_slot(slot)
        except Exception:
            slot.initialized = False
        finally:
            async with self._pool_lock:
                slot.busy = False
                idle = [s for s in self._pool if not s.busy]
                if len(self._pool) > settings.max_warm_pages and len(idle) > 1:
                    try:
                        if not slot.page.is_closed():
                            await slot.page.close()
                        self._pool.remove(slot)
                        self._page_to_slot.pop(slot.page, None)
                    except Exception:
                        pass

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

    async def send_chat_message(self, slot: PageSlot, message: str) -> bool:
        """Types and submits a prompt into the Google AI search input box."""
        try:
            res = await slot.page.evaluate(SEND_CHAT_MESSAGE_JS, message) or {}
        except Exception as exc:
            print(f"[PAGE #{slot.slot_id}] Submit failed: {exc}")
            return False
        if not res.get("ok"):
            return False
        if res.get("needsEnterKey"):
            try:
                await slot.page.keyboard.press("Enter")
            except Exception:
                pass
        return True

    async def submit_via_search_url(
        self, slot: PageSlot, query: str, vsrid: str, gsessionid: str
    ) -> None:
        """Loads AI Mode with a Lens-uploaded image encoded in the URL."""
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
    ) -> tuple[PageSlot | None, str | None]:
        """Acquires a slot, optionally attaches files, and submits the prompt."""
        from app.attachments.lens import attach_files_to_page, lens_upload_image

        await asyncio.wait_for(self.ready_event.wait(), timeout=60.0)
        slot = await self.acquire_slot()

        try:
            current_url = slot.page.url or ""
            if force_new or not slot.initialized or "google.com/search" not in current_url:
                await self.initialize_slot(slot)

            slot.clear_queue()

            chunks = split_query_chunks(query, settings.max_turn_chars)
            first_query = chunks[0]

            if (
                settings.lens_direct_upload
                and files
                and len(files) == 1
                and files[0].mime.startswith("image/")
                and len(urllib.parse.urlencode({"q": first_query})) <= 7800
            ):
                try:
                    vsrid, new_gsid = await lens_upload_image(slot.page, files[0])
                    await self.submit_via_search_url(slot, first_query, vsrid, new_gsid)
                    if len(chunks) == 1:
                        return slot, None
                except Exception as exc:
                    print(f"[PAGE #{slot.slot_id}] Direct crupload failed ({exc}); falling back to file chooser.")
                    if files:
                        attach_err = await attach_files_to_page(slot.page, files)
                        if attach_err:
                            await self.release_slot(slot)
                            return None, attach_err
                    if not await self.send_chat_message(slot, first_query):
                        await self.release_slot(slot)
                        return None, "Could not locate the Google AI chat input box."
            else:
                if files:
                    attach_err = await attach_files_to_page(slot.page, files)
                    if attach_err:
                        await self.release_slot(slot)
                        return None, attach_err

                if not await self.send_chat_message(slot, first_query):
                    await self.initialize_slot(slot)
                    slot.clear_queue()
                    if files:
                        attach_err = await attach_files_to_page(slot.page, files)
                        if attach_err:
                            await self.release_slot(slot)
                            return None, attach_err
                    if not await self.send_chat_message(slot, first_query):
                        await self.release_slot(slot)
                        return None, "Could not locate the Google AI chat input box."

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
            await self.release_slot(slot)
            return None, str(exc)


browser_manager = BrowserManager()
