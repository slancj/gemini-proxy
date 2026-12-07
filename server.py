import asyncio
import atexit
import base64
import hashlib
import ipaddress
import random
import mimetypes
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import sys
import subprocess
from dataclasses import dataclass
import io
import json
import os
import threading
import time
import uuid

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes
    import win32api
    import win32clipboard
    import win32con
    import win32gui
    import win32ui
else:
    ctypes = None
    wintypes = None


from aiohttp import web
from flask import Flask, Response, jsonify, request, render_template_string, stream_with_context
from flask_cors import CORS
from PIL import Image
from selenium.common.exceptions import (
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
import undetected_chromedriver as uc

# ----------------- Configuration -----------------
HEADLESS = False              # Must be False for desktop visibility
MAX_WAIT = 45                 # Max seconds to wait for entire multi-part AI response
POST_COMPLETE_GRACE = 1.0     # Seconds to wait after completion markers in case Part 2 arrives
STABLE_FOR = 2.4              # Fallback idle seconds required if toolbar buttons haven't enabled yet
POLL_INTERVAL = 0.08          # Fast poll interval (80ms) to pipe browser stream to client
FLASK_PORT = int(os.environ.get("PORT", "5000"))
WS_PORT = int(os.environ.get("WS_PORT", "5004"))
JPEG_QUALITY = int(os.environ.get("STREAM_QUALITY", "65"))
TARGET_FPS = int(os.environ.get("STREAM_FPS", "30"))
MAX_WARM_WINDOWS = int(os.environ.get("MAX_WARM_WINDOWS", "2"))

# Google Account Login Settings
GOOGLE_EMAIL = "presidentanvil@gmail.com"
GOOGLE_PASSWORD = "Crazygrand123"
CHROME_PROFILE_DIR = os.path.abspath("./chrome_profile")  # Persists login session across runs
LOGIN_TIMEOUT = 20            # Seconds to wait for email/password fields
TWO_FA_WAIT_TIMEOUT = 90      # Seconds to wait if Google requests 2FA/Passkey confirmation
GOOGLE_AI_HOME_URL = "https://www.google.com/search?udm=50"
TARGET_MODEL_NAME = "4 Argon"
# -------------------------------------------------

if IS_WINDOWS:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        ctypes.windll.user32.SetProcessDPIAware()

# ----------------- Chrome Driver & Concurrency Setup -----------------
driver_lock = threading.RLock()
pool_lock = threading.Lock()
startup_ready_event = threading.Event()


@dataclass
class WindowSlot:
    slot_id: int
    handle: str
    busy: bool = False
    initialized: bool = False
    turn_counter: int = 0


window_pool: list[WindowSlot] = []
next_slot_id = 1


def get_installed_chrome_major_version() -> int | None:
    """Reads the installed Chrome major version so ChromeDriver always matches."""
    if IS_WINDOWS:
        try:
            chrome_path = uc.find_chrome_executable()
            if chrome_path and os.path.exists(chrome_path):
                info = win32api.GetFileVersionInfo(chrome_path, "\\")
                return win32api.HIWORD(info["FileVersionMS"])
        except Exception as e:
            print(f"[CHROME] Windows version auto-detect failed: {e}")
    else:
        try:
            out = subprocess.check_output(["google-chrome", "--version"]).decode()
            m = re.search(r"(\d+)\.", out)
            if m:
                return int(m.group(1))
        except Exception as e:
            print(f"[CHROME] Linux version auto-detect failed: {e}")
    return 156


if not IS_WINDOWS:
    display = os.environ.get("DISPLAY", ":99")
    os.environ["DISPLAY"] = display
    try:
        subprocess.check_call(["xdpyinfo", "-display", display], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        print(f"[XVFB] Starting Xvfb on display {display}...")
        xvfb_proc = subprocess.Popen(["Xvfb", display, "-screen", "0", "1920x1080x24", "-ac"])
        atexit.register(lambda: xvfb_proc.terminate())
        time.sleep(1.0)

options = uc.ChromeOptions()
options.add_argument("--disable-blink-features=AutomationControlled")
options.add_argument("--no-first-run")
options.add_argument("--no-default-browser-check")
options.add_argument("--window-size=1200,900")
options.add_argument("--disable-background-timer-throttling")
options.add_argument("--disable-backgrounding-occluded-windows")
options.add_argument("--disable-renderer-backgrounding")
if not IS_WINDOWS:
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
if CHROME_PROFILE_DIR:
    options.add_argument(f"--user-data-dir={CHROME_PROFILE_DIR}")
    # Clear stale singleton locks from a copied/unclean profile
    for lock in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            os.remove(os.path.join(CHROME_PROFILE_DIR, lock))
        except OSError:
            pass

chrome_major = get_installed_chrome_major_version()
print(f"[CHROME] Launching Chrome with ChromeDriver v{chrome_major}...")

_chrome_bin = os.environ.get("CHROME_BIN") or None
driver = uc.Chrome(
    options=options,
    headless=HEADLESS,
    version_main=chrome_major,
    use_subprocess=True,
    browser_executable_path=_chrome_bin,
)
driver.set_script_timeout(15)
atexit.register(lambda: driver.quit())

INTERCEPTOR_JS = r"""
(() => {
    if (window.__folifHookInstalled) return;
    window.__folifHookInstalled = true;

    window.__capturedFolifUrl = window.__capturedFolifUrl || null;
    window.__capturedFolifBody = "";
    window.__folifChunkQueue = [];
    window.__folifActiveStreams = 0;
    window.__folifLastActivity = 0;
    window.__folifStreamStarted = false;
    window.__folifStreamComplete = false;

    const extractUrlString = (input) => {
        if (typeof input === "string") return input;
        if (input && typeof input.url === "string") return input.url;
        if (input && typeof input.href === "string") return input.href;
        return "";
    };

    const isFolifUrl = (rawUrl) => typeof rawUrl === "string" && rawUrl.includes("/async/folif");

    const appendChunkToTurn = (chunkText) => {
        if (typeof chunkText === "string" && chunkText.length > 0) {
            window.__folifChunkQueue.push(chunkText);
            window.__capturedFolifBody = (window.__capturedFolifBody || "") + chunkText;
            window.__folifLastActivity = Date.now();
            window.__folifStreamComplete = false;
        }
    };

    const beginFolifRequest = (rawUrl) => {
        if (isFolifUrl(rawUrl)) {
            try {
                window.__capturedFolifUrl = new URL(rawUrl, location.origin).toString();
            } catch (e) {
                window.__capturedFolifUrl = rawUrl;
            }
        }
        // Accumulate across multiple /async/folif requests in the same turn
        window.__folifStreamStarted = true;
        window.__folifStreamComplete = false;
        window.__folifActiveStreams = (window.__folifActiveStreams || 0) + 1;
        window.__folifLastActivity = Date.now();
    };

    const finishFolifRequest = () => {
        window.__folifActiveStreams = Math.max(0, (window.__folifActiveStreams || 1) - 1);
        window.__folifLastActivity = Date.now();
        if (window.__folifActiveStreams === 0) {
            window.__folifStreamComplete = true;
        }
    };

    const origFetch = window.fetch;
    window.fetch = async function(input, init) {
        const url = extractUrlString(input);
        const isFolif = isFolifUrl(url) && (!init || !init.__fromProxy);
        if (isFolif) {
            beginFolifRequest(url);
        }
        try {
            const response = await origFetch.apply(this, arguments);
            if (isFolif) {
                const cloned = response.clone();
                if (cloned.body && cloned.body.getReader) {
                    (async () => {
                        const reader = cloned.body.getReader();
                        const decoder = new TextDecoder();
                        try {
                            while (true) {
                                const { done, value } = await reader.read();
                                if (done) break;
                                const chunk = decoder.decode(value, { stream: true });
                                if (chunk) appendChunkToTurn(chunk);
                            }
                            const tail = decoder.decode();
                            if (tail) appendChunkToTurn(tail);
                        } catch (e) {
                        } finally {
                            finishFolifRequest();
                        }
                    })();
                } else {
                    cloned.text().then((text) => {
                        if (text) appendChunkToTurn(text);
                    }).catch(() => {}).finally(() => {
                        finishFolifRequest();
                    });
                }
            }
            return response;
        } catch (err) {
            if (isFolif) {
                finishFolifRequest();
            }
            throw err;
        }
    };

    const origOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(method, url) {
        try {
            const urlStr = extractUrlString(url);
            if (isFolifUrl(urlStr)) {
                let lastLen = 0;
                this.addEventListener("loadstart", () => {
                    lastLen = 0;
                    beginFolifRequest(urlStr);
                });
                const drainProgress = () => {
                    try {
                        const fullText = this.responseText || "";
                        if (fullText.length > lastLen) {
                            const newChunk = fullText.slice(lastLen);
                            lastLen = fullText.length;
                            appendChunkToTurn(newChunk);
                        }
                    } catch (e) {}
                };
                this.addEventListener("progress", drainProgress);
                this.addEventListener("readystatechange", () => {
                    if (this.readyState === 3 || this.readyState === 4) {
                        drainProgress();
                    }
                    if (this.readyState === 4) {
                        finishFolifRequest();
                    }
                });
                this.addEventListener("error", finishFolifRequest);
                this.addEventListener("abort", finishFolifRequest);
                this.addEventListener("timeout", finishFolifRequest);
            }
        } catch (e) {}
        return origOpen.apply(this, arguments);
    };
})();
"""


# Installed before page load (like INTERCEPTOR_JS). It:
#  1. Records every <input type=file> that the page "clicks" (and suppresses the native OS file
#     dialog) so we can fill it programmatically after pressing "+" -> "Add files".
#  2. Tracks in-flight uploads to Lens' /crupload endpoint so we know when an upload has finished.
FILE_HOOK_JS = r"""
(() => {
    if (window.__fileHookInstalled) return;
    window.__fileHookInstalled = true;

    window.__fileInputs = [];
    window.__crStarted = 0;
    window.__crPending = 0;

    const origInputClick = HTMLInputElement.prototype.click;
    HTMLInputElement.prototype.click = function() {
        if (this.type === "file") {
            window.__fileInputs.push(this);
            if (!this.isConnected) {
                this.style.display = "none";
                (document.body || document.documentElement).appendChild(this);
            }
            return;
        }
        return origInputClick.apply(this, arguments);
    };

    const isCr = (u) => typeof u === "string" && u.includes("crupload");
    const crStart = () => { window.__crStarted++; window.__crPending++; };
    const crEnd = () => { window.__crPending = Math.max(0, window.__crPending - 1); };

    const origFetch = window.fetch;
    window.fetch = function(input, init) {
        const url = typeof input === "string" ? input : ((input && input.url) || "");
        if (!isCr(url)) return origFetch.apply(this, arguments);
        crStart();
        return origFetch.apply(this, arguments).then(
            (r) => { crEnd(); return r; },
            (e) => { crEnd(); throw e; }
        );
    };

    const origOpen = XMLHttpRequest.prototype.open;
    const origSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function(method, url) {
        try { this.__crUrl = String((url && url.href) || url || ""); } catch (e) {}
        return origOpen.apply(this, arguments);
    };
    XMLHttpRequest.prototype.send = function() {
        if (isCr(this.__crUrl)) {
            crStart();
            this.addEventListener("loadend", crEnd);
        }
        return origSend.apply(this, arguments);
    };
})();
"""


def activate_window_handle(handle: str):
    if driver.current_window_handle != handle:
        driver.switch_to.window(handle)


def install_interceptor_in_current_window():
    """Enables CDP Page domain and registers INTERCEPTOR_JS before document load AND in current page."""
    try:
        driver.execute_cdp_cmd("Page.enable", {})
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": INTERCEPTOR_JS})
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": FILE_HOOK_JS})
    except Exception:
        pass
    try:
        driver.execute_script(INTERCEPTOR_JS)
        driver.execute_script(FILE_HOOK_JS)
    except Exception:
        pass


with driver_lock:
    install_interceptor_in_current_window()


def trigger_model_chooser_js(model_name: str = TARGET_MODEL_NAME):
    js_code = """
    const targetModel = arguments[0];
    document.querySelectorAll('*').forEach(element => {
        if (element.getAttribute('aria-label') && element.getAttribute('aria-label').includes("dd files,")) {
            element.click();
        }
    });

    setTimeout(() => {
        const option = document.querySelector(`[aria-label='${targetModel}']`);
        if (option) option.click();
    }, 500);
    """
    try:
        driver.execute_script(js_code, model_name)
    except Exception as e:
        print(f"[MODEL] Could not select model '{model_name}': {e}")


# ----------------- Full Desktop Capture & Remote Input -----------------

if IS_WINDOWS:
    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class CURSORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hCursor", wintypes.HANDLE),
            ("ptScreenPos", POINT),
        ]

    CURSOR_SHOWING = 0x00000001
    DI_NORMAL = 0x0003


def get_virtual_screen_bounds() -> tuple[int, int, int, int]:
    if IS_WINDOWS:
        left = ctypes.windll.user32.GetSystemMetrics(76)
        top = ctypes.windll.user32.GetSystemMetrics(77)
        width = ctypes.windll.user32.GetSystemMetrics(78)
        height = ctypes.windll.user32.GetSystemMetrics(79)
        if width <= 0 or height <= 0:
            width = ctypes.windll.user32.GetSystemMetrics(0)
            height = ctypes.windll.user32.GetSystemMetrics(1)
            left, top = 0, 0
        return left, top, width, height
    return 0, 0, 1920, 1080


def capture_desktop_jpeg(quality: int = 65) -> bytes | None:
    if IS_WINDOWS:
        left, top, width, height = get_virtual_screen_bounds()
        if width <= 0 or height <= 0:
            return None
        screen_dc = ctypes.windll.user32.GetDC(0)
        if not screen_dc:
            return None
        mfc_dc = win32ui.CreateDCFromHandle(screen_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        save_bitmap = win32ui.CreateBitmap()
        save_bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
        save_dc.SelectObject(save_bitmap)
        try:
            ctypes.windll.gdi32.BitBlt(
                save_dc.GetSafeHdc(), 0, 0, width, height, screen_dc, left, top, win32con.SRCCOPY
            )
            bmpinfo = save_bitmap.GetInfo()
            bmpstr = save_bitmap.GetBitmapBits(True)
            img = Image.frombuffer("RGB", (bmpinfo["bmWidth"], bmpinfo["bmHeight"]), bmpstr, "raw", "BGRX", 0, 1)
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=quality)
            return buffer.getvalue()
        except Exception as e:
            print(f"[CAPTURE ERROR] {e}")
            return None
        finally:
            win32gui.DeleteObject(save_bitmap.GetHandle())
            save_dc.DeleteDC()
            mfc_dc.DeleteDC()
            ctypes.windll.user32.ReleaseDC(0, screen_dc)
    else:
        try:
            from PIL import ImageGrab
            disp = os.environ.get("DISPLAY", ":99")
            img = ImageGrab.grab(xdisplay=disp)
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=quality)
            return buffer.getvalue()
        except Exception:
            return None


def handle_remote_control_event(data: dict):
    if IS_WINDOWS:
        try:
            ev_type = data.get("type")
            left, top, width, height = get_virtual_screen_bounds()
            if ev_type in ("mousemove", "mousedown", "mouseup"):
                rx = max(0.0, min(1.0, float(data.get("x", 0.0))))
                ry = max(0.0, min(1.0, float(data.get("y", 0.0))))
                abs_x = int(left + rx * width)
                abs_y = int(top + ry * height)
                win32api.SetCursorPos((abs_x, abs_y))
                if ev_type in ("mousedown", "mouseup"):
                    button = int(data.get("button", 0))
                    is_down = (ev_type == "mousedown")
                    flag_map = {
                        0: win32con.MOUSEEVENTF_LEFTDOWN if is_down else win32con.MOUSEEVENTF_LEFTUP,
                        1: win32con.MOUSEEVENTF_MIDDLEDOWN if is_down else win32con.MOUSEEVENTF_MIDDLEUP,
                        2: win32con.MOUSEEVENTF_RIGHTDOWN if is_down else win32con.MOUSEEVENTF_RIGHTUP,
                    }
                    flag = flag_map.get(button)
                    if flag:
                        win32api.mouse_event(flag, abs_x, abs_y, 0, 0)
        except Exception:
            pass
    else:
        try:
            ev_type = data.get("type")
            disp = os.environ.get("DISPLAY", ":99")
            env = dict(os.environ, DISPLAY=disp)
            if ev_type in ("mousemove", "mousedown", "mouseup"):
                rx = max(0.0, min(1.0, float(data.get("x", 0.0))))
                ry = max(0.0, min(1.0, float(data.get("y", 0.0))))
                abs_x = int(rx * 1920)
                abs_y = int(ry * 1080)
                if ev_type == "mousemove":
                    subprocess.run(["xdotool", "mousemove", str(abs_x), str(abs_y)], env=env, timeout=1)
                elif ev_type == "mousedown":
                    btn = "1" if data.get("button", 0) == 0 else "3"
                    subprocess.run(["xdotool", "mousemove", str(abs_x), str(abs_y), "mousedown", btn], env=env, timeout=1)
                elif ev_type == "mouseup":
                    btn = "1" if data.get("button", 0) == 0 else "3"
                    subprocess.run(["xdotool", "mousemove", str(abs_x), str(abs_y), "mouseup", btn], env=env, timeout=1)
            elif ev_type == "type_text":
                text = data.get("text", "")
                if text:
                    subprocess.run(["xdotool", "type", "--delay", "10", text], env=env, timeout=2)
            elif ev_type == "keydown":
                key = data.get("key", "")
                if key == "Enter":
                    subprocess.run(["xdotool", "key", "Return"], env=env, timeout=1)
                elif key == "Backspace":
                    subprocess.run(["xdotool", "key", "BackSpace"], env=env, timeout=1)
        except Exception:
            pass

async def ws_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    connected_clients.add(ws)
    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                try:
                    payload = json.loads(msg.data)
                    await asyncio.to_thread(handle_remote_control_event, payload)
                except Exception:
                    pass
    finally:
        connected_clients.discard(ws)
    return ws


async def stream_broadcaster():
    frame_interval = 1.0 / max(1, TARGET_FPS)
    while True:
        if not connected_clients:
            await asyncio.sleep(0.2)
            continue
        jpeg_bytes = await asyncio.to_thread(capture_desktop_jpeg, JPEG_QUALITY)
        if jpeg_bytes and connected_clients:
            dead = []
            for client in list(connected_clients):
                try:
                    await client.send_bytes(jpeg_bytes)
                except Exception:
                    dead.append(client)
            for client in dead:
                connected_clients.discard(client)
        await asyncio.sleep(frame_interval)


def start_ws_server():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    ws_app = web.Application()
    ws_app.router.add_get("/ws", ws_handler)

    async def start_background(app):
        app["broadcast_task"] = asyncio.create_task(stream_broadcaster())

    async def cleanup_background(app):
        app["broadcast_task"].cancel()
        await app["broadcast_task"]

    ws_app.on_startup.append(start_background)
    ws_app.on_cleanup.append(cleanup_background)

    runner = web.AppRunner(ws_app)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, host="0.0.0.0", port=WS_PORT)
    loop.run_until_complete(site.start())
    loop.run_forever()


threading.Thread(target=start_ws_server, daemon=True).start()


# ----------------- Google Login & Multi-Window Pool Setup -----------------

def dismiss_post_login_prompts():
    try:
        driver.execute_script("""
            const skipLabels = ["not now", "skip", "remind me later", "cancel"];
            const buttons = Array.from(document.querySelectorAll("button, [role='button']"));
            for (const btn of buttons) {
                const text = (btn.innerText || btn.textContent || "").trim().toLowerCase();
                if (skipLabels.includes(text) && btn.offsetParent !== null) {
                    btn.click();
                    break;
                }
            }
        """)
    except Exception:
        pass


def is_logged_into_google() -> bool:
    try:
        cookies = {c["name"] for c in driver.get_cookies()}
        if "SID" in cookies and "SSID" in cookies:
            return True
        has_avatar = driver.execute_script("""
            const els = Array.from(document.querySelectorAll("a[aria-label*='Google Account:'], a[href*='SignOutOptions']"));
            return els.some(el => el.offsetParent !== null);
        """)
        return bool(has_avatar)
    except Exception:
        return False


def initialize_slot_ai_search(slot: WindowSlot):
    """
    Registers the CDP stream interceptor BEFORE navigating so `window.fetch` and
    `XMLHttpRequest` are hooked before Google's scripts load.
    """
    print(f"[WINDOW #{slot.slot_id}] Opening Google Search AI site: {GOOGLE_AI_HOME_URL}")
    with driver_lock:
        activate_window_handle(slot.handle)
        install_interceptor_in_current_window()
        driver.get(GOOGLE_AI_HOME_URL)

    time.sleep(0.5)

    with driver_lock:
        activate_window_handle(slot.handle)
        install_interceptor_in_current_window()
        driver.refresh()

    time.sleep(0.8)

    with driver_lock:
        activate_window_handle(slot.handle)
        install_interceptor_in_current_window()
        trigger_model_chooser_js(TARGET_MODEL_NAME)

    time.sleep(0.85)
    slot.turn_counter = 0
    slot.initialized = True


def acquire_window_slot() -> WindowSlot:
    global next_slot_id

    with pool_lock:
        with driver_lock:
            try:
                live_handles = set(driver.window_handles)
            except Exception:
                live_handles = set()

        for s in list(window_pool):
            if live_handles and s.handle not in live_handles and not s.busy:
                window_pool.remove(s)

        for slot in window_pool:
            if not slot.busy:
                slot.busy = True
                print(f"[POOL] Reusing idle Window #{slot.slot_id} (handle={slot.handle})")
                return slot

        with driver_lock:
            driver.switch_to.new_window("window")
            new_handle = driver.current_window_handle
            install_interceptor_in_current_window()

        slot = WindowSlot(
            slot_id=next_slot_id,
            handle=new_handle,
            busy=True,
            initialized=False,
            turn_counter=0
        )
        next_slot_id += 1
        window_pool.append(slot)
        active_count = sum(1 for s in window_pool if s.busy)
        print(
            f"[POOL] All windows busy! Opened new Window #{slot.slot_id} "
            f"(concurrent active prompts: {active_count})"
        )
        return slot


def release_window_slot(slot: WindowSlot):
    with pool_lock:
        slot.busy = False
        idle_slots = [s for s in window_pool if not s.busy]
        if len(window_pool) > MAX_WARM_WINDOWS and len(idle_slots) > 1:
            with driver_lock:
                try:
                    if len(driver.window_handles) > 1 and slot.handle in driver.window_handles:
                        activate_window_handle(slot.handle)
                        driver.close()
                        window_pool.remove(slot)
                        remaining = driver.window_handles
                        if remaining:
                            driver.switch_to.window(remaining[0])
                        print(f"[POOL] Closed excess idle Window #{slot.slot_id}")
                except Exception:
                    pass


def login_to_google_and_open_ai_search():
    global next_slot_id
    print("[LOGIN] Checking Google authentication status...")
    login_url = (
        "https://accounts.google.com/ServiceLogin"
        "?hl=en&passive=true&continue=https://www.google.com/"
    )
    with driver_lock:
        install_interceptor_in_current_window()
        driver.get(login_url)
    time.sleep(1.5)

    with driver_lock:
        logged_in = is_logged_into_google() and "accounts.google.com" not in driver.current_url

    if logged_in:
        print("[LOGIN] Existing Google session detected.")
    else:
        if not GOOGLE_EMAIL or GOOGLE_EMAIL == "your_email@gmail.com":
            print("[LOGIN] WARNING: Set GOOGLE_EMAIL and GOOGLE_PASSWORD in server.py or env vars.")
            print("[LOGIN] Waiting up to 90s for manual sign-in in the Chrome window...")
        else:
            with driver_lock:
                try:
                    driver.execute_script("""
                        const items = Array.from(document.querySelectorAll("*"));
                        for (const el of items) {
                            if ((el.innerText || "").trim() === "Use another account" && el.offsetParent !== null) {
                                el.click();
                                break;
                            }
                        }
                    """)
                    time.sleep(1.0)

                    print(f"[LOGIN] Entering email for {GOOGLE_EMAIL}...")
                    email_input = WebDriverWait(driver, LOGIN_TIMEOUT).until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "input[type='email'], #identifierId"))
                    )
                    email_input.clear()
                    for ch in GOOGLE_EMAIL:
                        email_input.send_keys(ch)
                        time.sleep(0.03)
                    email_input.send_keys(Keys.ENTER)

                    print("[LOGIN] Waiting for password field...")
                    password_input = WebDriverWait(driver, LOGIN_TIMEOUT).until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "input[type='password'], input[name='Passwd']"))
                    )
                    time.sleep(0.5)
                    password_input.clear()
                    for ch in GOOGLE_PASSWORD:
                        password_input.send_keys(ch)
                        time.sleep(0.03)
                    password_input.send_keys(Keys.ENTER)
                    print("[LOGIN] Credentials submitted. Waiting for authentication redirect...")

                except TimeoutException:
                    print("[LOGIN] Automated input timed out (or challenge presented). Waiting for completion...")
                except Exception as e:
                    print(f"[LOGIN] Error during automated credential entry: {e}")

        deadline = time.time() + TWO_FA_WAIT_TIMEOUT
        while time.time() < deadline:
            with driver_lock:
                dismiss_post_login_prompts()
                current_url = driver.current_url
                done = (
                    ("www.google.com" in current_url and "accounts.google.com" not in current_url)
                    or "myaccount.google.com" in current_url
                    or is_logged_into_google()
                )
            if done:
                print("[LOGIN] Successfully logged into Google account.")
                break
            time.sleep(1.0)
        else:
            print("[LOGIN] Warning: Login wait timed out. Proceeding to Google Search AI anyway.")

    with pool_lock:
        with driver_lock:
            primary_handle = driver.current_window_handle
        primary_slot = WindowSlot(
            slot_id=next_slot_id,
            handle=primary_handle,
            busy=True,
            initialized=False,
            turn_counter=0
        )
        next_slot_id += 1
        window_pool.append(primary_slot)

    try:
        initialize_slot_ai_search(primary_slot)
    finally:
        with pool_lock:
            primary_slot.busy = False
        startup_ready_event.set()
        print("[READY] Primary window initialized and ready for streaming requests.")


# ----------------- Browser Stream Drainer & DOM Scraper -----------------

DRAIN_BROWSER_STREAM_JS = r"""
return (() => {
    // 1. Drain any newly arrived raw chunks from /async/folif
    const rawChunks = Array.isArray(window.__folifChunkQueue)
        ? window.__folifChunkQueue.splice(0, window.__folifChunkQueue.length)
        : [];
    const newRawChunk = rawChunks.join("");

    const streamStarted = Boolean(window.__folifStreamStarted);
    const streamComplete = Boolean(window.__folifStreamComplete);
    const activeStreams = window.__folifActiveStreams || 0;

    // Check if the page UI shows a "Stop" button (indicating generation is still in progress)
    const stopBtns = Array.from(document.querySelectorAll(
        "button[aria-label*='Stop'], [role='button'][aria-label*='Stop']"
    ));
    const uiStopVisible = stopBtns.some(el => el && el.offsetParent !== null);

    const noiseSelectors = [
        "script", "style", "noscript", "svg", "button",
        "[data-ignore-copy]", "[data-xid='Gd7Hsc']", "[data-subtree='aimba']",
        "[data-key='aimhl']", "[role='dialog']", "[role='alert']", "[role='status']",
        "h3.MheKwc", "[data-container-id='4']", "[data-container-id='rhs-col']"
    ].join(",");

    const blockSelector = ".n6owBd.awi2gc, .AHmQrc, ul.XSq4R, ol.XSq4R, table, pre";

    const extractStructuredText = (rootNode, offscreenHost) => {
        const clone = rootNode.cloneNode(true);
        clone.querySelectorAll(noiseSelectors).forEach(el => el.remove());

        offscreenHost.innerHTML = "";
        offscreenHost.appendChild(clone);

        clone.querySelectorAll("pre").forEach(pre => {
            const rawCode = (pre.innerText || pre.textContent || "").replace(/\r\n/g, "\n").trimEnd();
            if (rawCode) {
                pre.textContent = "\n```\n" + rawCode + "\n```\n";
                pre.setAttribute("data-preformatted-code", "true");
            }
        });

        const rawBlocks = Array.from(clone.querySelectorAll(blockSelector));
        const blocks = rawBlocks.filter(b => !rawBlocks.some(other => other !== b && other.contains(b)));

        if (blocks.length > 0) {
            const parts = [];
            for (const b of blocks) {
                if (b.tagName === "PRE" || b.hasAttribute("data-preformatted-code")) {
                    const codeText = (b.textContent || "").trim();
                    if (codeText) parts.push(codeText);
                } else if (b.tagName === "OL") {
                    const items = Array.from(b.querySelectorAll("li"))
                        .map((li, idx) => `${idx + 1}. ` + (li.innerText || li.textContent || "").replace(/[ \t]+/g, " ").trim())
                        .filter(t => !/^\d+\.\s*$/.test(t));
                    if (items.length) parts.push(items.join("\n"));
                } else if (b.tagName === "UL") {
                    const items = Array.from(b.querySelectorAll("li"))
                        .map(li => "• " + (li.innerText || li.textContent || "").replace(/[ \t]+/g, " ").trim())
                        .filter(t => t !== "•");
                    if (items.length) parts.push(items.join("\n"));
                } else if (b.querySelector("[data-preformatted-code]")) {
                    const mixedText = (b.innerText || b.textContent || "").replace(/\n{3,}/g, "\n\n").trim();
                    if (mixedText) parts.push(mixedText);
                } else {
                    const t = (b.innerText || b.textContent || "")
                        .replace(/[ \t]+/g, " ")
                        .replace(/\n{3,}/g, "\n\n")
                        .trim();
                    if (t) parts.push(t);
                }
            }
            return parts.join("\n\n").trim();
        }

        return (clone.innerText || clone.textContent || "")
            .replace(/[ \t]+/g, " ")
            .replace(/\n{3,}/g, "\n\n")
            .trim();
    };

    const offscreen = document.createElement("div");
    offscreen.style.cssText = "position:fixed;left:-99999px;top:0;visibility:hidden;pointer-events:none;";
    document.body.appendChild(offscreen);

    let folifAnswer = "";
    let folifFull = "";
    const domTurns = [];

    try {
        // 2. Parse cumulative /async/folif stream buffer if available
        const rawBody = window.__capturedFolifBody || "";
        if (rawBody) {
            const cleanHtml = rawBody.replace(/^\)\]\}'\s*/, "");
            const parser = new DOMParser();
            const doc = parser.parseFromString(cleanHtml, "text/html");

            const aimflBlocks = Array.from(doc.body.querySelectorAll("[data-subtree='aimfl']"))
                .map(el => (el.innerText || el.textContent || "").trim())
                .filter(Boolean);
            if (aimflBlocks.length > 0) {
                folifAnswer = aimflBlocks[aimflBlocks.length - 1];
            }

            let contentRoots = Array.from(doc.body.querySelectorAll("[data-target-container-id='5']"));
            if (contentRoots.length === 0) {
                contentRoots = [doc.body];
            }

            const fullParts = [];
            for (const root of contentRoots) {
                const part = extractStructuredText(root, offscreen);
                if (part) fullParts.push(part);
            }

            folifFull = fullParts.join("\n\n").trim();
            if (!folifFull && folifAnswer) folifFull = folifAnswer;
            if (!folifAnswer && folifFull) folifAnswer = folifFull;
        }

        // 3. Scrape live DOM turns
        let containers = Array.from(document.querySelectorAll("[data-container-id='main-col']"));
        if (containers.length === 0) {
            containers = Array.from(document.querySelectorAll("[data-scope-id='turn']"));
        }
        if (containers.length === 0) {
            containers = Array.from(document.querySelectorAll("[data-subtree='aimc']"));
        }

        for (const turn of containers) {
            const turnRoot = turn.closest("[data-scope-id='turn'], [data-subtree='aimc']") || turn.parentElement || turn;
            const aimflEl = turnRoot.querySelector("[data-subtree='aimfl']");
            const shortText = aimflEl ? (aimflEl.innerText || aimflEl.textContent || "").trim() : "";

            // Only mark complete when aimRenderComplete has enabled the Copy/Feedback buttons
            const actionButtons = Array.from(turnRoot.querySelectorAll(
                "button[aria-label='Copy text'], button[aria-label='Good response'], button[aria-label='Bad response']"
            ));
            const buttonsEnabled = actionButtons.length > 0 && actionButtons.every(
                btn => !btn.disabled && !btn.hasAttribute("disabled") && btn.getAttribute("aria-disabled") !== "true"
            );

            const mainCol = turn.hasAttribute("data-container-id")
                ? turn
                : (turn.querySelector("[data-container-id='main-col']") || turn);

            const fullText = extractStructuredText(mainCol, offscreen);

            if (shortText || fullText) {
                domTurns.push({
                    answer: shortText || fullText,
                    full_ai_response: fullText || shortText,
                    is_complete: buttonsEnabled && !uiStopVisible
                });
            }
        }
    } finally {
        offscreen.remove();
    }

    return {
        new_raw_chunk: newRawChunk,
        stream_started: streamStarted,
        stream_complete: streamComplete && activeStreams === 0 && !uiStopVisible,
        active_streams: activeStreams + (uiStopVisible ? 1 : 0),
        folif_answer: folifAnswer,
        folif_full: folifFull,
        turns: domTurns
    };
})();
"""


def drain_slot_stream(slot: WindowSlot) -> dict:
    with driver_lock:
        try:
            activate_window_handle(slot.handle)
            return driver.execute_script(DRAIN_BROWSER_STREAM_JS) or {}
        except WebDriverException:
            return {}


def reset_slot_stream_state(slot: WindowSlot):
    with driver_lock:
        try:
            activate_window_handle(slot.handle)
            driver.execute_script("""
                window.__capturedFolifBody = "";
                window.__folifChunkQueue = [];
                window.__folifActiveStreams = 0;
                window.__folifLastActivity = 0;
                window.__folifStreamStarted = false;
                window.__folifStreamComplete = false;
                if (window.performance && performance.clearResourceTimings) {
                    performance.clearResourceTimings();
                }
            """)
        except Exception:
            pass


SEND_CHAT_MESSAGE_JS = r"""
const [message, done] = arguments;

(async () => {
    const sleep = (ms) => new Promise(r => setTimeout(r, ms));

    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 10 && rect.height > 10 && el.offsetParent !== null;
    };

    const findInputBox = () => {
        const els = Array.from(document.querySelectorAll(
            ".ITIRGe, textarea, [role='textbox'], div[contenteditable='true']"
        )).filter(isVisible);
        return els.length ? els[els.length - 1] : null;
    };

    const findSendButton = () => {
        const btns = Array.from(document.querySelectorAll(
            ".uMMzHc.OEueve, button[aria-label*='Send'], button[aria-label*='Submit'], button[type='submit']"
        )).filter(el => el && el.isConnected && el.offsetParent !== null && !el.disabled);
        return btns.length ? btns[btns.length - 1] : null;
    };

    try {
        const modalSelectors = [
            "button[aria-label*='Close']",
            "button[aria-label*='Dismiss']",
            "button[aria-label*='Stay signed out']",
            "div[role='dialog'] button"
        ];
        for (const s of modalSelectors) {
            const b = document.querySelector(s);
            if (b && b.offsetParent !== null) {
                b.click();
                break;
            }
        }

        let box = findInputBox();
        if (!box) {
            return done({ ok: false, reason: "no_input_box" });
        }

        box.scrollIntoView({ block: "center" });
        box.click();
        box.focus();

        await sleep(70);

        box = findInputBox() || document.activeElement;
        if (!box) {
            return done({ ok: false, reason: "lost_input_box" });
        }
        box.focus();

        let inserted = false;
        try {
            document.execCommand("selectAll", false, null);
            inserted = document.execCommand("insertText", false, message);
        } catch (e) {
            inserted = false;
        }

        const currentVal = ((box.value !== undefined ? box.value : box.innerText) || "").trim();
        if (!inserted || !currentVal) {
            if ("value" in box) {
                const proto = box.tagName === "TEXTAREA"
                    ? window.HTMLTextAreaElement.prototype
                    : window.HTMLInputElement.prototype;
                const nativeSetter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
                if (nativeSetter) {
                    nativeSetter.call(box, message);
                } else {
                    box.value = message;
                }
            } else {
                box.textContent = message;
            }
        }

        box.dispatchEvent(new InputEvent("input", { bubbles: true, data: message, inputType: "insertText" }));
        box.dispatchEvent(new Event("change", { bubbles: true }));

        await sleep(140);

        const sendBtn = findSendButton();
        if (sendBtn) {
            sendBtn.click();
            await sleep(80);
        }

        const afterBox = findInputBox();
        const remaining = afterBox
            ? ((afterBox.value !== undefined ? afterBox.value : afterBox.innerText) || "").trim()
            : "";

        if (!sendBtn || remaining === message.trim()) {
            const target = afterBox || document.activeElement;
            if (target && target.isConnected) {
                target.focus();
                const evInit = {
                    key: "Enter",
                    code: "Enter",
                    keyCode: 13,
                    which: 13,
                    bubbles: true,
                    cancelable: true
                };
                target.dispatchEvent(new KeyboardEvent("keydown", evInit));
                target.dispatchEvent(new KeyboardEvent("keypress", evInit));
                target.dispatchEvent(new KeyboardEvent("keyup", evInit));
            }
            return done({ ok: true, needsEnterKey: true });
        }

        return done({ ok: true, needsEnterKey: false });
    } catch (err) {
        return done({ ok: false, error: err.toString() });
    }
})();
"""


def send_chat_message_in_slot(slot: WindowSlot, message: str) -> bool:
    with driver_lock:
        try:
            activate_window_handle(slot.handle)
            res = driver.execute_async_script(SEND_CHAT_MESSAGE_JS, message) or {}
        except (StaleElementReferenceException, WebDriverException) as e:
            print(f"[WINDOW #{slot.slot_id}] JS submit retry due to: {e}")
            return False

        if not res.get("ok"):
            return False

        if res.get("needsEnterKey"):
            try:
                active_el = driver.switch_to.active_element
                if active_el:
                    active_el.send_keys(Keys.ENTER)
            except (StaleElementReferenceException, WebDriverException):
                pass

        return True


_ATTACHMENT_BANNER_RE = re.compile(r"^\s*You sent:[^\n]*(?:\n|$)", re.IGNORECASE)


def strip_attachment_banner(text: str) -> str:
    """Google adds a screen-reader line ("You sent: 1 image and said: ...") to turns with attachments."""
    if not text:
        return text
    return _ATTACHMENT_BANNER_RE.sub("", text, count=1).strip()


def is_thinking_placeholder(text: str) -> bool:
    cleaned = text.strip().lower()
    if not cleaned:
        return True
    placeholders = (
        "thinking",
        "thinking...",
        "searching",
        "searching...",
        "generating",
        "generating...",
        "looking up",
    )
    return cleaned in placeholders


def stream_slot_events(slot: WindowSlot, query: str, previous_turns: list[dict]):
    """
    Streams chunks to the client in real time while waiting through brief inter-part
    delays so multi-part responses are never cut off early.
    """
    start = time.time()
    prev_count = len(previous_turns)
    prev_texts = {t.get("full_ai_response", "") for t in previous_turns if t.get("full_ai_response")}

    emitted_full = ""
    emitted_short = ""

    last_folif_text = ""
    last_dom_text = ""
    last_change_time = time.time()
    has_received_content = False

    while time.time() - start < MAX_WAIT:
        snap = drain_slot_stream(slot)
        new_raw_chunk = snap.get("new_raw_chunk") or ""
        stream_complete = bool(snap.get("stream_complete", False))
        active_streams = int(snap.get("active_streams", 0))
        folif_full = snap.get("folif_full") or ""
        folif_answer = snap.get("folif_answer") or folif_full
        turns = snap.get("turns") or []

        dom_full = ""
        dom_answer = ""
        dom_complete = False
        if len(turns) > prev_count:
            latest = turns[-1]
            dom_full = latest.get("full_ai_response") or ""
            dom_answer = latest.get("answer") or dom_full
            dom_complete = bool(latest.get("is_complete", False))
        elif turns:
            latest = turns[-1]
            candidate_text = latest.get("full_ai_response") or ""
            if candidate_text and candidate_text not in prev_texts:
                dom_full = candidate_text
                dom_answer = latest.get("answer") or dom_full
                dom_complete = bool(latest.get("is_complete", False))

        folif_full = strip_attachment_banner(folif_full)
        folif_answer = strip_attachment_banner(folif_answer)
        dom_full = strip_attachment_banner(dom_full)
        dom_answer = strip_attachment_banner(dom_answer)

        if is_thinking_placeholder(folif_full):
            folif_full = ""
            folif_answer = ""
        if is_thinking_placeholder(dom_full):
            dom_full = ""
            dom_answer = ""

        # Reset idle timer whenever raw network chunks OR new text arrive in either source
        if new_raw_chunk:
            last_change_time = time.time()
        if folif_full and folif_full != last_folif_text:
            last_folif_text = folif_full
            last_change_time = time.time()
        if dom_full and dom_full != last_dom_text:
            last_dom_text = dom_full
            last_change_time = time.time()

        # Pick whichever source currently has the fuller multi-part text
        if len(folif_full) >= len(dom_full) and folif_full:
            best_full = folif_full
            best_short = folif_answer or folif_full
            source_mode = "folif_stream"
        elif dom_full:
            best_full = dom_full
            best_short = dom_answer or dom_full
            source_mode = "dom_stream"
        else:
            best_full = emitted_full
            best_short = emitted_short
            source_mode = "folif_stream"

        text_delta = ""
        if best_full and best_full != emitted_full:
            has_received_content = True
            if best_full.startswith(emitted_full):
                text_delta = best_full[len(emitted_full):]
            else:
                text_delta = best_full
            emitted_full = best_full
            emitted_short = best_short

        if new_raw_chunk or text_delta:
            yield {
                "status": "streaming",
                "mode": source_mode,
                "model": TARGET_MODEL_NAME,
                "window_id": slot.slot_id,
                "turn": slot.turn_counter + 1,
                "query": query,
                "delta": text_delta,
                "raw_chunk": new_raw_chunk,
                "answer": emitted_short,
                "full ai response": emitted_full,
                "done": False,
            }

        idle_time = time.time() - last_change_time

        is_finished = False
        if has_received_content and active_streams == 0:
            if dom_complete and idle_time >= POST_COMPLETE_GRACE:
                is_finished = True
            elif stream_complete and idle_time >= STABLE_FOR:
                is_finished = True
            elif idle_time >= STABLE_FOR:
                is_finished = True

        if is_finished:
            slot.turn_counter += 1
            yield {
                "status": "success",
                "mode": source_mode,
                "model": TARGET_MODEL_NAME,
                "window_id": slot.slot_id,
                "turn": slot.turn_counter,
                "query": query,
                "delta": "",
                "raw_chunk": "",
                "answer": emitted_short,
                "full ai response": emitted_full,
                "done": True,
            }
            return

        time.sleep(POLL_INTERVAL)

    if emitted_full or emitted_short:
        slot.turn_counter += 1
        yield {
            "status": "success",
            "mode": "stream_timeout_partial",
            "model": TARGET_MODEL_NAME,
            "window_id": slot.slot_id,
            "turn": slot.turn_counter,
            "query": query,
            "delta": "",
            "raw_chunk": "",
            "answer": emitted_short,
            "full ai response": emitted_full,
            "done": True,
        }
    else:
        yield {
            "status": "not_found",
            "window_id": slot.slot_id,
            "query": query,
            "message": f"Response timed out after {MAX_WAIT}s.",
            "done": True,
        }


# ----------------- File Attachments -----------------
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
FILE_UPLOAD_TIMEOUT = 40       # Max seconds to wait for Lens' /crupload to finish per file
FILE_UPLOAD_START_GRACE = 6.0  # If no /crupload request starts within this long, assume none is needed
FILE_UPLOAD_SETTLE = 0.6       # Extra pause after an upload so the UI registers the attachment

_DATA_URI_RE = re.compile(r"^data:([^;,]*)((?:;[^;,]*)*),(.*)$", re.DOTALL)


def _decode_base64(payload: str) -> bytes:
    payload = re.sub(r"\s+", "", payload or "")
    payload = payload.replace("-", "+").replace("_", "/")
    payload += "=" * (-len(payload) % 4)
    try:
        return base64.b64decode(payload)
    except Exception:
        raise ValueError("Invalid base64 data in attachment.")


def _decode_data_uri(uri: str) -> tuple[bytes, str]:
    m = _DATA_URI_RE.match(uri.strip())
    if not m:
        raise ValueError("Malformed data URI in attachment.")
    mime = m.group(1) or "application/octet-stream"
    if ";base64" in m.group(2):
        return _decode_base64(m.group(3)), mime
    return urllib.parse.unquote_to_bytes(m.group(3)), mime


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _fetch_remote_attachment(url: str) -> tuple[bytes, str]:
    """Downloads an http(s) attachment. Refuses private/loopback hosts and redirects (SSRF guard)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Unsupported attachment URL: {url[:80]}")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        raise ValueError(f"Could not resolve attachment host: {parsed.hostname}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError("Attachment URLs pointing at private or local addresses are not allowed.")

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with opener.open(req, timeout=20) as resp:
            data = resp.read(MAX_ATTACHMENT_BYTES + 1)
            mime = resp.headers.get_content_type()
    except urllib.error.HTTPError as e:
        raise ValueError(f"Failed to download attachment ({e.code}): {url[:80]}")
    except Exception as e:
        raise ValueError(f"Failed to download attachment: {e}")
    return data, mime


def make_attachment(data: bytes, mime: str | None, name: str | None, index: int = 1, stem: str = "file") -> dict:
    if not data:
        raise ValueError("Attachment is empty.")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"Attachment exceeds the {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB limit.")
    mime = (mime or "").split(";")[0].strip() or (mimetypes.guess_type(name or "")[0] or "application/octet-stream")
    if not name:
        name = f"{stem}-{index}{mimetypes.guess_extension(mime) or ''}"
    return {"name": os.path.basename(name) or f"{stem}-{index}", "mime": mime, "data": data}


def load_attachment(source: str, name: str | None = None, mime: str | None = None,
                    index: int = 1, stem: str = "file") -> dict:
    """`source` may be a data: URI, an http(s) URL, or raw base64."""
    source = (source or "").strip()
    if not source:
        raise ValueError("Attachment has no data.")
    if source.startswith("data:"):
        data, detected = _decode_data_uri(source)
    elif source.lower().startswith(("http://", "https://")):
        data, detected = _fetch_remote_attachment(source)
        if not name:
            name = os.path.basename(urllib.parse.urlparse(source).path) or None
    else:
        data, detected = _decode_base64(source), "application/octet-stream"
    return make_attachment(data, mime or detected, name, index, stem)


def parse_files_payload(raw_files) -> list[dict]:
    """Parses the `files` list accepted by POST /search: [{name, type, data | url}, ...]."""
    if not raw_files:
        return []
    if not isinstance(raw_files, list):
        raise ValueError("'files' must be an array.")
    if len(raw_files) > MAX_ATTACHMENTS:
        raise ValueError(f"At most {MAX_ATTACHMENTS} files are allowed per request.")
    out = []
    for i, f in enumerate(raw_files, 1):
        if isinstance(f, str):
            f = {"data": f}
        if not isinstance(f, dict):
            raise ValueError("Each entry in 'files' must be an object or string.")
        source = f.get("data") or f.get("url") or f.get("file_data") or ""
        out.append(load_attachment(
            source, name=f.get("name") or f.get("filename"), mime=f.get("type") or f.get("mime"), index=i,
        ))
    return out


ATTACH_FILE_JS = r"""
const [file, done] = arguments;

(async () => {
    const sleep = (ms) => new Promise(r => setTimeout(r, ms));
    const visible = (el) => {
        if (!el || !el.isConnected) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const fullClick = (el) => {
        for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
            const Ctor = type.startsWith("pointer") ? PointerEvent : MouseEvent;
            el.dispatchEvent(new Ctor(type, { bubbles: true, cancelable: true, view: window }));
        }
    };
    const pick = (list) => list.find(visible) || list[0] || null;

    try {
        window.__fileInputs = [];

        // The "Add files" menu entry; its label is exactly "Add files" (the "+" button's label is longer).
        const findMenuItem = () => pick(Array.from(document.querySelectorAll("[aria-label='Add files']")));
        let item = findMenuItem();

        if (!item) {
            const plus = pick(Array.from(document.querySelectorAll("[aria-label*='dd files,']")));
            if (!plus) return done({ ok: false, reason: "no_plus_button" });
            fullClick(plus);
            for (let i = 0; i < 25 && !item; i++) {
                await sleep(100);
                item = findMenuItem();
            }
            if (!item) return done({ ok: false, reason: "no_add_files_item" });
        }

        fullClick(item);

        let input = null;
        for (let i = 0; i < 25 && !input; i++) {
            await sleep(100);
            input = window.__fileInputs[window.__fileInputs.length - 1] || null;
        }
        if (!input) {
            const inputs = Array.from(document.querySelectorAll("input[type='file']"));
            input = inputs[inputs.length - 1] || null;
        }
        if (!input) return done({ ok: false, reason: "no_file_input" });

        const bin = atob(file.b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);

        const dt = new DataTransfer();
        dt.items.add(new File([bytes], file.name, { type: file.type || "application/octet-stream" }));
        input.files = dt.files;
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.dispatchEvent(new Event("change", { bubbles: true }));

        return done({ ok: true });
    } catch (err) {
        return done({ ok: false, reason: "exception", error: err.toString() });
    }
})();
"""


def attach_files_to_slot(slot: WindowSlot, files: list[dict]) -> str | None:
    """
    Attaches files to the current Google AI chat box via "+" -> "Add files", one at a time,
    then waits for each Lens /crupload upload to finish. Returns an error string or None.
    """
    for f in files:
        payload = {"name": f["name"], "type": f["mime"], "b64": base64.b64encode(f["data"]).decode("ascii")}
        res: dict = {}
        for attempt in range(2):
            with driver_lock:
                try:
                    activate_window_handle(slot.handle)
                    driver.execute_script(FILE_HOOK_JS)
                    driver.execute_script("window.__crStarted = 0; window.__crPending = 0;")
                    res = driver.execute_async_script(ATTACH_FILE_JS, payload) or {}
                except WebDriverException as e:
                    res = {"ok": False, "reason": "webdriver_error", "error": str(e)[:200]}
            if res.get("ok"):
                break
            time.sleep(0.5)

        if not res.get("ok"):
            reason = res.get("reason") or "unknown"
            print(f"[WINDOW #{slot.slot_id}] Attach failed for {f['name']!r}: {res}")
            return f"Could not attach file '{f['name']}' ({reason})."

        print(f"[WINDOW #{slot.slot_id}] Attached {f['name']!r} ({len(f['data'])} bytes); waiting for upload...")
        start = time.time()
        while time.time() - start < FILE_UPLOAD_TIMEOUT:
            with driver_lock:
                try:
                    activate_window_handle(slot.handle)
                    started, pending = driver.execute_script(
                        "return [window.__crStarted || 0, window.__crPending || 0];"
                    )
                except WebDriverException:
                    break
            if started == 0 and time.time() - start > FILE_UPLOAD_START_GRACE:
                break
            if started > 0 and pending == 0:
                break
            time.sleep(0.25)
        time.sleep(FILE_UPLOAD_SETTLE)
    return None


# ----------------- Direct Lens upload (/v1/crupload) -----------------
# Reverse-engineered from the page's own traffic:
#   1. GET  /v1/gsessionid            -> JSON {sessionId, gwsSessionId, routingInfo{cell, task, ...LroToken}}
#   2. POST /v1/crupload?gsessionid=<sessionId>   (protobuf body: metadata + JPEG bytes)
#        -> base64 protobuf: field 2.7.2 = new gsessionid, 2.7.6 = routing descriptor
#   3. Navigate to /search?udm=50&q=...&vsrid=<metadata+descriptor, base64url>&gsessionid=<new>&lns_mode=cvst&vit=img&csuir=1
# Requests are authenticated with the logged-in session via SAPISIDHASH headers, computed in-page.
# Only a single image is supported this way; anything else falls back to the "+" -> "Add files" UI flow.
LENS_DIRECT_UPLOAD = True
LENS_API_BASE = "https://lensfrontend-pa.clients6.google.com"
LENS_API_KEY = "AIzaSyBwQcjgmXUAsw5r4FZXO5t8_EZ_aUm_TGE"  # public web key embedded in Google's own page
LENS_MAX_IMAGE_SIDE = 2048
# Picking a model in the UI just adds `arv=<n>` to the search URL (observed: "4 Argon" -> arv=3).
# Set to None to use Google's default model. Keep in sync with TARGET_MODEL_NAME.
LENS_MODEL_ARV = 3


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb_var(field: int, n: int) -> bytes:
    return _pb_varint(field << 3) + _pb_varint(n)


def _pb_bytes(field: int, b: bytes) -> bytes:
    return _pb_varint(field << 3 | 2) + _pb_varint(len(b)) + b


def _pb_str(field: int, s: str) -> bytes:
    return _pb_bytes(field, s.encode("utf-8"))


def _pb_decode(b: bytes) -> list | None:
    """Minimal protobuf decoder -> [(field, wiretype, value)], or None if `b` isn't valid protobuf."""
    out, i = [], 0

    def varint(i):
        r = shift = 0
        while True:
            c = b[i]
            i += 1
            r |= (c & 0x7F) << shift
            if not c & 0x80:
                return r, i
            shift += 7

    try:
        while i < len(b):
            key, i = varint(i)
            field, wire = key >> 3, key & 7
            if field == 0:
                return None
            if wire == 0:
                v, i = varint(i)
            elif wire == 1:
                v, i = b[i:i + 8], i + 8
            elif wire == 5:
                v, i = b[i:i + 4], i + 4
            elif wire == 2:
                n, i = varint(i)
                if i + n > len(b):
                    return None
                v, i = b[i:i + n], i + n
            else:
                return None
            out.append((field, wire, v))
    except IndexError:
        return None
    return out


def _pb_find(items: list | None, path: list[int]):
    for field, _wire, value in items or []:
        if field == path[0]:
            if len(path) == 1:
                return value
            found = _pb_find(_pb_decode(value), path[1:]) if isinstance(value, bytes) else None
            if found is not None:
                return found
    return None


def _lens_prepare_image(att: dict) -> bytes:
    """The page re-encodes images to JPEG before upload; do the same (flatten alpha, cap the size)."""
    img = Image.open(io.BytesIO(att["data"]))
    img.load()
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    img.thumbnail((LENS_MAX_IMAGE_SIDE, LENS_MAX_IMAGE_SIDE))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


LENS_FETCH_JS = r"""
const [method, path, bodyB64, apiKey, done] = arguments;
(async () => {
    try {
        const origin = "https://www.google.com";
        const cookies = {};
        document.cookie.split("; ").forEach(c => {
            const i = c.indexOf("=");
            cookies[c.slice(0, i)] = c.slice(i + 1);
        });
        const ts = Math.floor(Date.now() / 1000);
        const sha1 = async (s) => Array.from(new Uint8Array(
            await crypto.subtle.digest("SHA-1", new TextEncoder().encode(s))
        )).map(b => b.toString(16).padStart(2, "0")).join("");

        const parts = [];
        for (const [scheme, name] of [
            ["SAPISIDHASH", "SAPISID"], ["SAPISID1PHASH", "__Secure-1PAPISID"], ["SAPISID3PHASH", "__Secure-3PAPISID"]
        ]) {
            if (cookies[name]) parts.push(`${scheme} ${ts}_${await sha1(`${ts} ${cookies[name]} ${origin}`)}`);
        }
        if (!parts.length) return done({ ok: false, reason: "not_signed_in" });

        const headers = {
            "authorization": parts.join(" "),
            "x-goog-api-key": apiKey,
            "x-goog-authuser": "0",
            "x-goog-encode-response-if-executable": "base64",
        };
        const init = { method, headers, credentials: "include" };
        if (bodyB64) {
            const bin = atob(bodyB64);
            const u8 = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
            headers["content-type"] = "application/x-protobuf";
            init.body = u8;
        }
        const r = await fetch("https://lensfrontend-pa.clients6.google.com" + path, init);
        done({ ok: r.ok, status: r.status, text: await r.text() });
    } catch (e) {
        done({ ok: false, reason: "exception", error: String(e) });
    }
})();
"""


def _lens_fetch(slot: WindowSlot, method: str, path: str, body: bytes | None = None) -> dict:
    with driver_lock:
        activate_window_handle(slot.handle)
        return driver.execute_async_script(
            LENS_FETCH_JS, method, path, base64.b64encode(body).decode("ascii") if body else None, LENS_API_KEY
        ) or {}


def lens_upload_image(slot: WindowSlot, att: dict) -> tuple[str, str]:
    """Uploads one image straight to Lens' crupload. Returns (vsrid, gsessionid) for the search URL."""
    jpeg = _lens_prepare_image(att)

    sess = _lens_fetch(slot, "GET", "/v1/gsessionid")
    if not sess.get("ok"):
        raise RuntimeError(f"gsessionid failed: {sess.get('reason') or sess.get('status')}")
    sess_json = json.loads(sess["text"])
    routing = sess_json["routingInfo"]
    token = routing["multimodalUnderstandingLroToken"]

    routing_pb = (
        _pb_str(4, routing["cell"]) + _pb_var(5, int(routing["task"])) +
        _pb_bytes(8, _pb_str(1, token["id"]) + _pb_bytes(2, _pb_str(1, token["backend"]["bnsAddress"])))
    )
    r1, uid16, now_us = random.getrandbits(64), os.urandom(16), int(time.time() * 1_000_000)
    mime = att["mime"] if att["mime"].startswith("image/") else "image/jpeg"

    def meta(routing_bytes: bytes) -> bytes:
        return (
            _pb_var(1, r1) + _pb_var(2, 1) + _pb_var(3, 1) + _pb_bytes(4, uid16) +
            _pb_bytes(6, routing_bytes) + _pb_var(7, now_us) + _pb_var(10, 0) + _pb_str(13, mime)
        )

    context = (
        _pb_var(1, 3) + _pb_var(2, 38) +
        _pb_bytes(4, _pb_str(1, "en-US") + _pb_str(2, "US") + _pb_str(3, "America/New_York"))
    )
    body = _pb_bytes(1,
        _pb_bytes(1, _pb_bytes(3, meta(routing_pb)) + _pb_bytes(4, context)) +
        _pb_bytes(3, _pb_bytes(1, _pb_bytes(1, jpeg)) + _pb_bytes(3, _pb_bytes(6, _pb_var(1, 1)))) +
        _pb_bytes(4, b"")
    )

    up = _lens_fetch(slot, "POST", "/v1/crupload?gsessionid=" + urllib.parse.quote(sess_json["sessionId"]), body)
    if not up.get("ok"):
        raise RuntimeError(f"crupload failed: {up.get('reason') or up.get('status')}")

    resp = _pb_decode(_decode_base64(up["text"]))
    new_gsid = _pb_find(resp, [2, 7, 2])
    new_routing = _pb_find(resp, [2, 7, 6])
    if not new_gsid or not new_routing:
        raise RuntimeError("unexpected crupload response format")

    vsrid = base64.urlsafe_b64encode(meta(new_routing)).rstrip(b"=").decode("ascii")
    return vsrid, new_gsid.decode("ascii")


def submit_via_search_url(slot: WindowSlot, query: str, vsrid: str, gsessionid: str):
    """Loads AI Mode with the query + uploaded image encoded in the URL (this also submits the prompt)."""
    params = {
        "udm": 50, "q": query, "vsrid": vsrid, "gsessionid": gsessionid,
        "lns_mode": "cvst", "vit": "img", "csuir": 1,
    }
    if LENS_MODEL_ARV is not None:
        params["arv"] = LENS_MODEL_ARV
    url = "https://www.google.com/search?" + urllib.parse.urlencode(params)
    with driver_lock:
        activate_window_handle(slot.handle)
        install_interceptor_in_current_window()
        driver.get(url)
    slot.initialized = True


def prepare_slot_and_submit(query: str, force_new: bool = False, files: list[dict] | None = None) -> tuple[WindowSlot, list[dict], str | None]:
    """Acquires an idle (or new) window, submits the prompt, and returns the slot for streaming."""
    startup_ready_event.wait(timeout=TWO_FA_WAIT_TIMEOUT + 15)
    slot = acquire_window_slot()

    try:
        with driver_lock:
            activate_window_handle(slot.handle)
            current_url = driver.current_url or ""

        if force_new or not slot.initialized or "google.com/search" not in current_url:
            initialize_slot_ai_search(slot)

        with driver_lock:
            activate_window_handle(slot.handle)
            install_interceptor_in_current_window()

        initial_snap = drain_slot_stream(slot)
        previous_turns = initial_snap.get("turns") or []
        reset_slot_stream_state(slot)

        if LENS_DIRECT_UPLOAD and files and len(files) == 1 and files[0]["mime"].startswith("image/"):
            try:
                vsrid, new_gsid = lens_upload_image(slot, files[0])
                submit_via_search_url(slot, query, vsrid, new_gsid)
                print(f"[WINDOW #{slot.slot_id}] Image uploaded directly via crupload; streaming AI response for: {query!r}")
                return slot, [], None
            except Exception as e:
                print(f"[WINDOW #{slot.slot_id}] Direct crupload failed ({e}); falling back to UI upload...")

        if files:
            attach_err = attach_files_to_slot(slot, files)
            if attach_err:
                release_window_slot(slot)
                return slot, [], attach_err
            reset_slot_stream_state(slot)

        if not send_chat_message_in_slot(slot, query):
            print(f"[WINDOW #{slot.slot_id}] Input box not found; resetting window session...")
            initialize_slot_ai_search(slot)
            initial_snap = drain_slot_stream(slot)
            previous_turns = initial_snap.get("turns") or []
            reset_slot_stream_state(slot)
            if files:
                attach_err = attach_files_to_slot(slot, files)
                if attach_err:
                    release_window_slot(slot)
                    return slot, [], attach_err
                reset_slot_stream_state(slot)
            if not send_chat_message_in_slot(slot, query):
                release_window_slot(slot)
                return slot, [], "Could not locate the Google AI chat input box."

        print(f"[WINDOW #{slot.slot_id}] Streaming AI response for: {query!r}")
        return slot, previous_turns, None
    except Exception as e:
        release_window_slot(slot)
        return slot, [], str(e)


# ----------------- Flask Web App -----------------
app = Flask(__name__)
CORS(app)


DEFAULT_VIEWER_HTML = '''<!DOCTYPE html>
<html>
<head><title>Gemini 4 Argon Proxy</title></head>
<body style="margin:0; background:#121212; color:#fff; font-family:sans-serif; text-align:center; padding:20px;">
  <h2>Gemini 4 Argon Google AI Proxy</h2>
  <p>Status: Running on NucBoi Linux | API: http://localhost:5000/v1</p>
  <canvas id="screen" width="1280" height="720" style="border:1px solid #333; border-radius:8px; max-width:95vw; background:#000;"></canvas>
  <script>
    const canvas = document.getElementById('screen');
    const ctx = canvas.getContext('2d');
    const ws = new WebSocket("ws://" + location.hostname + ":5004/ws");
    ws.binaryType = 'blob';
    ws.onmessage = async (e) => {
      const bmp = await createImageBitmap(e.data);
      ctx.drawImage(bmp, 0, 0, canvas.width, canvas.height);
    };
  </script>
</body>
</html>'''

@app.route("/", methods=["GET"])
def view_stream():
    if os.path.exists("screenViewer.html"):
        with open("screenViewer.html", "r", encoding="utf-8") as file:
            return render_template_string(file.read())
    return render_template_string(DEFAULT_VIEWER_HTML)


@app.route("/search", methods=["GET", "POST"])
def proxy_search():
    """
    Streams a single, backwards-compatible `application/json` object by default:
      - Streamed updates are emitted live as numbered keys ("0", "1", "2", ...).
      - When the AI finishes, the top-level backwards-compatible fields
        ("status", "mode", "model", "window_id", "turn", "query", "answer", "full ai response")
        are written at the root of the JSON object before closing `}`.
    """
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        query = payload.get("q", "").strip()
        force_new = bool(payload.get("reset", False))
        out_format = str(payload.get("format", request.args.get("format", "json"))).lower()
        stream_flag = payload.get("stream", request.args.get("stream", "1"))
        include_raw = str(payload.get("include_raw", request.args.get("include_raw", "0"))).lower() in ("1", "true")
    else:
        query = request.args.get("q", "").strip()
        force_new = request.args.get("reset", "0") in ("1", "true", "True")
        out_format = request.args.get("format", "json").lower()
        stream_flag = request.args.get("stream", "1")
        include_raw = request.args.get("include_raw", "0").lower() in ("1", "true")

    use_streaming = str(stream_flag).lower() not in ("0", "false", "no")

    if not query:
        return jsonify({"status": "error", "message": "Missing 'q' parameter."}), 400

    files = []
    if request.method == "POST":
        try:
            files = parse_files_payload(payload.get("files"))
        except ValueError as ve:
            return jsonify({"status": "error", "query": query, "message": str(ve)}), 400

    slot, previous_turns, err = prepare_slot_and_submit(query, force_new=force_new, files=files)
    if err:
        return jsonify({"status": "error", "window_id": slot.slot_id, "query": query, "message": err}), 500

    # Non-streaming option (?stream=0) if a client wants to wait without numbered stream keys
    if not use_streaming:
        try:
            final_event = None
            for ev in stream_slot_events(slot, query, previous_turns):
                final_event = ev
            if final_event and final_event.get("status") == "success":
                return jsonify({
                    "status": "success",
                    "mode": final_event.get("mode"),
                    "model": TARGET_MODEL_NAME,
                    "window_id": slot.slot_id,
                    "turn": final_event.get("turn"),
                    "query": query,
                    "answer": final_event.get("answer", ""),
                    "full ai response": final_event.get("full ai response", "")
                }), 200
            return jsonify(final_event or {"status": "not_found", "query": query}), 404
        finally:
            release_window_slot(slot)

    if out_format in ("raw", "html"):
        mimetype = "text/html; charset=utf-8"
    elif out_format == "text":
        mimetype = "text/plain; charset=utf-8"
    elif out_format == "ndjson":
        mimetype = "application/x-ndjson"
    else:
        # Standard application/json so all existing clients/parsers work seamlessly
        mimetype = "application/json"

    def generate():
        try:
            if out_format in ("raw", "html"):
                for ev in stream_slot_events(slot, query, previous_turns):
                    raw_chunk = ev.get("raw_chunk", "")
                    if raw_chunk:
                        yield raw_chunk
                    elif ev.get("done") and not raw_chunk and ev.get("full ai response"):
                        yield ev.get("full ai response", "")
            elif out_format == "text":
                for ev in stream_slot_events(slot, query, previous_turns):
                    delta = ev.get("delta", "")
                    if delta:
                        yield delta
            elif out_format == "ndjson":
                for ev in stream_slot_events(slot, query, previous_turns):
                    yield json.dumps(ev, ensure_ascii=False) + "\n"
            else:
                # Default: Stream a single valid JSON object with numbered chunk indexes ("0", "1", ...)
                # followed by the top-level backwards-compatible fields at the root of the JSON object.
                yield "{\n"
                chunk_idx = 0
                final_ev = None

                for ev in stream_slot_events(slot, query, previous_turns):
                    if not ev.get("done"):
                        # Emit numbered index entry whenever new text delta (or raw chunk if requested) arrives
                        if ev.get("delta") or (include_raw and ev.get("raw_chunk")):
                            chunk_entry = {
                                "status": "streaming",
                                "mode": ev.get("mode"),
                                "window_id": ev.get("window_id"),
                                "turn": ev.get("turn"),
                                "query": ev.get("query"),
                                "delta": ev.get("delta", ""),
                                "answer": ev.get("answer", ""),
                                "full ai response": ev.get("full ai response", ""),
                                "done": False,
                            }
                            if include_raw:
                                chunk_entry["raw_chunk"] = ev.get("raw_chunk", "")

                            yield f'  "{chunk_idx}": {json.dumps(chunk_entry, ensure_ascii=False)},\n'
                            chunk_idx += 1
                    else:
                        final_ev = ev

                if final_ev and final_ev.get("status") == "success":
                    tail_fields = {
                        "status": "success",
                        "mode": final_ev.get("mode", "folif_stream"),
                        "model": TARGET_MODEL_NAME,
                        "window_id": slot.slot_id,
                        "turn": final_ev.get("turn", slot.turn_counter),
                        "query": query,
                        "answer": final_ev.get("answer", ""),
                        "full ai response": final_ev.get("full ai response", ""),
                        "done": True,
                    }
                else:
                    msg = (
                        final_ev.get("message")
                        if final_ev and final_ev.get("message")
                        else f"Response timed out after {MAX_WAIT}s."
                    )
                    tail_fields = {
                        "status": "not_found",
                        "mode": "timeout",
                        "model": TARGET_MODEL_NAME,
                        "window_id": slot.slot_id,
                        "turn": slot.turn_counter,
                        "query": query,
                        "answer": "",
                        "full ai response": "",
                        "message": msg,
                        "done": True,
                    }

                items = list(tail_fields.items())
                for i, (k, v) in enumerate(items):
                    comma = "," if i < len(items) - 1 else ""
                    yield f"  {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}{comma}\n"
                yield "}\n"
        finally:
            print(f"[WINDOW #{slot.slot_id}] Stream finished for: {query!r}")
            release_window_slot(slot)

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return Response(stream_with_context(generate()), mimetype=mimetype, headers=headers)


@app.route("/windows", methods=["GET"])
def pool_status():
    with pool_lock:
        data = [
            {
                "window_id": s.slot_id,
                "handle": s.handle,
                "busy": s.busy,
                "initialized": s.initialized,
                "turns": s.turn_counter
            }
            for s in window_pool
        ]
    return jsonify({"windows": data, "total": len(data)}), 200


def background_startup_login():
    login_to_google_and_open_ai_search()

# ----------------- Server-Side Saved Chats Storage -----------------
CHATS_DB_FILE = os.path.abspath("./chats_db.json")
chats_db_lock = threading.Lock()


def _load_chats_db() -> dict:
    if not os.path.exists(CHATS_DB_FILE):
        return {}
    try:
        with open(CHATS_DB_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"[CHATS DB] Failed to load {CHATS_DB_FILE}: {e}")
        return {}


def _save_chats_db(db: dict):
    tmp_path = CHATS_DB_FILE + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(db, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, CHATS_DB_FILE)
    except Exception as e:
        print(f"[CHATS DB] Failed to write {CHATS_DB_FILE}: {e}")


@app.route("/chat", methods=["GET"])
def serve_chat_ui():
    """Serves chat.html directly from the Flask server."""
    candidates = [
        os.path.join(os.path.dirname(__file__), "frontend", "chat.html"),
        os.path.join(os.path.dirname(__file__), "chat.html"),
    ]
    for path in candidates:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return Response(f.read(), mimetype="text/html; charset=utf-8")
    return jsonify({"status": "error", "message": "chat.html not found."}), 404


@app.route("/api/chats", methods=["GET"])
def api_list_chats():
    """Returns metadata for all saved chats sorted by newest update first."""
    with chats_db_lock:
        db = _load_chats_db()
        summaries = []
        for cid, chat in db.items():
            messages = chat.get("messages", [])
            summaries.append({
                "id": cid,
                "title": chat.get("title", "New Chat"),
                "model": chat.get("model", TARGET_MODEL_NAME),
                "created_at": chat.get("created_at", 0),
                "updated_at": chat.get("updated_at", 0),
                "message_count": len(messages),
                "preview": messages[-1].get("content", "")[:90] if messages else "",
            })
        summaries.sort(key=lambda x: x["updated_at"], reverse=True)
    return jsonify({"status": "success", "chats": summaries}), 200


@app.route("/api/chats", methods=["POST"])
def api_create_chat():
    """Creates a new saved chat on the server."""
    payload = request.get_json(silent=True) or {}
    now = time.time()
    chat_id = payload.get("id") or str(uuid.uuid4())
    title = (payload.get("title") or "New Chat").strip()[:80]
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []

    chat_obj = {
        "id": chat_id,
        "title": title,
        "model": payload.get("model") or TARGET_MODEL_NAME,
        "created_at": now,
        "updated_at": now,
        "messages": messages,
    }

    with chats_db_lock:
        db = _load_chats_db()
        db[chat_id] = chat_obj
        _save_chats_db(db)

    return jsonify({"status": "success", "chat": chat_obj}), 201


@app.route("/api/chats/<chat_id>", methods=["GET"])
def api_get_chat(chat_id: str):
    """Fetches a single saved chat including its full message history."""
    with chats_db_lock:
        db = _load_chats_db()
        chat = db.get(chat_id)
    if not chat:
        return jsonify({"status": "not_found", "message": "Chat not found."}), 404
    return jsonify({"status": "success", "chat": chat}), 200


@app.route("/api/chats/<chat_id>", methods=["PUT", "PATCH"])
def api_update_chat(chat_id: str):
    """Updates a chat's title or full message list on the server."""
    payload = request.get_json(silent=True) or {}
    now = time.time()

    with chats_db_lock:
        db = _load_chats_db()
        chat = db.get(chat_id)
        if not chat:
            chat = {
                "id": chat_id,
                "title": "New Chat",
                "model": TARGET_MODEL_NAME,
                "created_at": now,
                "updated_at": now,
                "messages": [],
            }

        if "title" in payload and payload["title"]:
            chat["title"] = str(payload["title"]).strip()[:80]
        if "model" in payload and payload["model"]:
            chat["model"] = str(payload["model"])
        if "messages" in payload and isinstance(payload["messages"], list):
            chat["messages"] = payload["messages"]

        if "append_message" in payload and isinstance(payload["append_message"], dict):
            chat.setdefault("messages", []).append(payload["append_message"])
            # Auto-title chat from first user prompt if still "New Chat"
            if chat.get("title") in ("New Chat", "Untitled") and payload["append_message"].get("role") == "user":
                raw_q = payload["append_message"].get("content", "").strip()
                if raw_q:
                    chat["title"] = (raw_q[:48] + "…") if len(raw_q) > 48 else raw_q

        chat["updated_at"] = now
        db[chat_id] = chat
        _save_chats_db(db)

    return jsonify({"status": "success", "chat": chat}), 200


@app.route("/api/chats/<chat_id>", methods=["DELETE"])
def api_delete_chat(chat_id: str):
    """Deletes a saved chat from the server."""
    with chats_db_lock:
        db = _load_chats_db()
        removed = db.pop(chat_id, None)
        if removed is not None:
            _save_chats_db(db)
    if not removed:
        return jsonify({"status": "not_found", "message": "Chat not found."}), 404
    return jsonify({"status": "success", "deleted_id": chat_id}), 200

# ----------------- OpenAI-Compatible API (/v1/...) -----------------
# Lets any OpenAI-format client (SDKs, LangChain, Open WebUI, Cursor, etc.) use the Google AI
# Search proxy by setting base_url to http://<host>:5000/v1
#
# Optional auth: set env var PROXY_API_KEY and clients must send "Authorization: Bearer <key>".
# If unset, any (or no) key is accepted.
PROXY_API_KEY = os.environ.get("PROXY_API_KEY", "").strip()
OPENAI_MODEL_ALIASES = ["4 Argon", "gemini-4-argon", "google-ai-mode", "4-argon"]


def _openai_error(message: str, status: int = 400, err_type: str = "invalid_request_error", code: str | None = None):
    return jsonify({"error": {"message": message, "type": err_type, "param": None, "code": code}}), status


def _openai_auth_error():
    """Returns an OpenAI-style 401 response if an API key is required and missing/wrong, else None."""
    if not PROXY_API_KEY:
        return None
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if token != PROXY_API_KEY:
        return _openai_error("Incorrect API key provided.", 401, "invalid_request_error", "invalid_api_key")
    return None


def _openai_content_to_text(content) -> str:
    """Flattens OpenAI message content (string or list of parts) into plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                ptype = part.get("type")
                if ptype in ("text", "input_text", "output_text"):
                    parts.append(str(part.get("text", "")))
                elif ptype == "input_audio":
                    parts.append("[audio omitted: not supported by this backend]")
                # image/file parts are uploaded as real attachments (see _openai_collect_attachments)
        return "\n".join(p for p in parts if p)
    return str(content)


def _openai_messages_to_prompt(messages: list, json_mode: bool = False) -> str:
    """
    Google AI Mode is a single-prompt chat box, while the OpenAI API is stateless and sends the
    full history on every call. Flatten the messages into one prompt.
    """
    system_parts, convo = [], []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        text = _openai_content_to_text(m.get("content")).strip()

        if role == "assistant" and m.get("tool_calls") and not text:
            text = "[called tools: " + ", ".join(
                str((tc.get("function") or {}).get("name", "")) for tc in m["tool_calls"] if isinstance(tc, dict)
            ) + "]"
        if not text:
            continue

        if role in ("system", "developer"):
            system_parts.append(text)
        elif role == "assistant":
            convo.append(("Assistant", text))
        elif role in ("tool", "function"):
            convo.append(("Tool result", text))
        else:
            convo.append(("User", text))

    suffix = "\n\nRespond with only valid JSON, no markdown fences or commentary." if json_mode else ""

    # Simple case: a lone user message needs no scaffolding.
    if not system_parts and len(convo) == 1 and convo[0][0] == "User":
        return convo[0][1] + suffix

    out = []
    if system_parts:
        out.append("Follow these instructions for the whole conversation:\n" + "\n\n".join(system_parts))
    if len(convo) > 1:
        out.append("Conversation so far:\n" + "\n\n".join(f"{who}: {text}" for who, text in convo[:-1]))
    if convo:
        who, text = convo[-1]
        if who == "User":
            out.append(f"Reply to this latest message:\n{text}")
        else:
            out.append(f"{who}: {text}\n\nContinue the conversation as the Assistant.")
    return "\n\n".join(out) + suffix


# Uploaded files (POST /v1/files) are kept in memory and can be referenced by "file_id" in messages.
OPENAI_FILES: dict[str, dict] = {}
OPENAI_FILES_LOCK = threading.Lock()


def _openai_collect_attachments(messages: list) -> list[dict]:
    """
    Pulls attachments out of OpenAI message content parts:
      {"type": "image_url", "image_url": {"url": "data:...|https://..."}}
      {"type": "file", "file": {"file_data": "data:...", "filename": "x.pdf"} | {"file_id": "file-..."}}
      plus the Responses-style "input_image" / "input_file" equivalents.
    """
    files, seen = [], set()

    def add(att: dict):
        key = hashlib.sha1(att["data"]).hexdigest()
        if key in seen:
            return
        seen.add(key)
        files.append(att)
        if len(files) > MAX_ATTACHMENTS:
            raise ValueError(f"At most {MAX_ATTACHMENTS} attachments are allowed per request.")

    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            idx = len(files) + 1

            if ptype in ("image_url", "input_image", "image"):
                ref = part.get("image_url") or part.get("url") or ""
                url = ref.get("url") if isinstance(ref, dict) else ref
                add(load_attachment(url, index=idx, stem="image"))

            elif ptype in ("file", "input_file"):
                f = part.get("file") if isinstance(part.get("file"), dict) else part
                file_id = f.get("file_id")
                if file_id:
                    with OPENAI_FILES_LOCK:
                        rec = OPENAI_FILES.get(file_id)
                    if not rec:
                        raise ValueError(f"No such file: '{file_id}'.")
                    add(make_attachment(rec["data"], rec["mime"], rec["filename"], idx))
                else:
                    source = f.get("file_data") or f.get("file_url") or ""
                    add(load_attachment(source, name=f.get("filename"), index=idx, stem="file"))
    return files


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def _openai_usage(prompt: str, completion: str) -> dict:
    p, c = _approx_tokens(prompt), _approx_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _openai_run_completion(prompt: str, model: str, object_kind: str, stream: bool, include_usage: bool,
                           files: list | None = None):
    """Shared engine for /v1/chat/completions and /v1/completions."""
    is_chat = object_kind == "chat.completion"
    completion_id = ("chatcmpl-" if is_chat else "cmpl-") + uuid.uuid4().hex[:24]
    created = int(time.time())

    # Each OpenAI request is self-contained, so always start a fresh Google AI conversation
    # to keep earlier requests from leaking into this one.
    slot, previous_turns, err = prepare_slot_and_submit(prompt, force_new=True, files=files)
    if err:
        return _openai_error(err, 500, "server_error", "backend_error")

    def make_choice(text: str | None, finish: str | None, role: bool = False):
        if is_chat:
            delta = {}
            if role:
                delta["role"] = "assistant"
            if text:
                delta["content"] = text
            return {"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}
        return {"index": 0, "text": text or "", "finish_reason": finish, "logprobs": None}

    if not stream:
        try:
            final_event = None
            for ev in stream_slot_events(slot, prompt, previous_turns):
                final_event = ev
        finally:
            release_window_slot(slot)

        if not final_event or final_event.get("status") != "success":
            return _openai_error(
                (final_event or {}).get("message") or f"Response timed out after {MAX_WAIT}s.",
                504, "server_error", "timeout",
            )

        text = final_event.get("full ai response") or final_event.get("answer") or ""
        finish = "length" if final_event.get("mode") == "stream_timeout_partial" else "stop"
        if is_chat:
            choice = {
                "index": 0,
                "message": {"role": "assistant", "content": text, "refusal": None},
                "finish_reason": finish,
                "logprobs": None,
            }
        else:
            choice = {"index": 0, "text": text, "finish_reason": finish, "logprobs": None}
        return jsonify({
            "id": completion_id,
            "object": object_kind,
            "created": created,
            "model": model,
            "choices": [choice],
            "usage": _openai_usage(prompt, text),
            "system_fingerprint": None,
        }), 200

    chunk_object = "chat.completion.chunk" if is_chat else "text_completion"

    def sse(choices: list) -> str:
        body = {
            "id": completion_id,
            "object": chunk_object,
            "created": created,
            "model": model,
            "choices": choices,
        }
        if include_usage:
            body["usage"] = None
        return f"data: {json.dumps(body, ensure_ascii=False)}\n\n"

    def generate():
        sent = ""
        finish = "stop"
        try:
            if is_chat:
                yield sse([make_choice(None, None, role=True)])

            for ev in stream_slot_events(slot, prompt, previous_turns):
                full = ev.get("full ai response") or ""
                # Only forward text that extends what was already sent (SSE can't retract text).
                if full.startswith(sent) and len(full) > len(sent):
                    piece = full[len(sent):]
                    sent = full
                    yield sse([make_choice(piece, None)])

                if ev.get("done"):
                    if ev.get("status") != "success":
                        err_body = {"error": {
                            "message": ev.get("message") or f"Response timed out after {MAX_WAIT}s.",
                            "type": "server_error", "code": "timeout",
                        }}
                        yield f"data: {json.dumps(err_body)}\n\n"
                    elif ev.get("mode") == "stream_timeout_partial":
                        finish = "length"
                    break

            yield sse([make_choice(None, finish)])
            if include_usage:
                body = {
                    "id": completion_id, "object": chunk_object, "created": created,
                    "model": model, "choices": [], "usage": _openai_usage(prompt, sent),
                }
                yield f"data: {json.dumps(body)}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            release_window_slot(slot)

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return Response(stream_with_context(generate()), mimetype="text/event-stream", headers=headers)


@app.route("/v1/models", methods=["GET"])
@app.route("/models", methods=["GET"])
def openai_list_models():
    bad = _openai_auth_error()
    if bad:
        return bad
    now = int(time.time())
    seen = set()
    model_list = []
    for m in [TARGET_MODEL_NAME] + OPENAI_MODEL_ALIASES:
        if m not in seen:
            seen.add(m)
            model_list.append({"id": m, "object": "model", "created": now, "owned_by": "google"})
    return jsonify({
        "object": "list",
        "data": model_list,
    }), 200


@app.route("/v1/models/<path:model_id>", methods=["GET"])
@app.route("/models/<path:model_id>", methods=["GET"])
def openai_get_model(model_id: str):
    bad = _openai_auth_error()
    if bad:
        return bad
    return jsonify({"id": model_id, "object": "model", "created": int(time.time()), "owned_by": "google"}), 200


@app.route("/v1/chat/completions", methods=["POST"])
@app.route("/chat/completions", methods=["POST"])
def openai_chat_completions():
    bad = _openai_auth_error()
    if bad:
        return bad

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _openai_error("Request body must be a JSON object.", 400)

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return _openai_error("'messages' is required and must be a non-empty array.", 400)

    response_format = payload.get("response_format") or {}
    json_mode = isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema")

    try:
        files = _openai_collect_attachments(messages)
    except ValueError as ve:
        return _openai_error(str(ve), 400)

    prompt = _openai_messages_to_prompt(messages, json_mode=json_mode)
    if not prompt.strip() and files:
        prompt = "Describe the attached file(s)."
    if not prompt.strip():
        return _openai_error("No usable text content found in 'messages'.", 400)

    stream_opts = payload.get("stream_options") or {}
    include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))

    return _openai_run_completion(
        prompt=prompt,
        model=str(payload.get("model") or TARGET_MODEL_NAME),
        object_kind="chat.completion",
        files=files,
        stream=bool(payload.get("stream", False)),
        include_usage=include_usage,
    )


@app.route("/v1/completions", methods=["POST"])
@app.route("/completions", methods=["POST"])
def openai_text_completions():
    """Legacy text-completions endpoint."""
    bad = _openai_auth_error()
    if bad:
        return bad

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _openai_error("Request body must be a JSON object.", 400)

    raw_prompt = payload.get("prompt")
    if isinstance(raw_prompt, list):
        raw_prompt = "\n".join(str(p) for p in raw_prompt)
    prompt = str(raw_prompt or "").strip()
    if not prompt:
        return _openai_error("'prompt' is required.", 400)

    stream_opts = payload.get("stream_options") or {}
    include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))

    return _openai_run_completion(
        prompt=prompt,
        model=str(payload.get("model") or TARGET_MODEL_NAME),
        object_kind="text_completion",
        stream=bool(payload.get("stream", False)),
        include_usage=include_usage,
    )


def _openai_file_object(rec: dict) -> dict:
    return {
        "id": rec["id"], "object": "file", "bytes": len(rec["data"]), "created_at": rec["created_at"],
        "filename": rec["filename"], "purpose": rec["purpose"], "status": "processed",
    }


@app.route("/v1/files", methods=["POST"])
@app.route("/files", methods=["POST"])
def openai_upload_file():
    bad = _openai_auth_error()
    if bad:
        return bad
    up = request.files.get("file")
    if up is None:
        return _openai_error("'file' is required (multipart/form-data).", 400)
    data = up.read(MAX_ATTACHMENT_BYTES + 1)
    try:
        att = make_attachment(data, up.mimetype, up.filename or "upload", 1)
    except ValueError as ve:
        return _openai_error(str(ve), 400)
    rec = {
        "id": "file-" + uuid.uuid4().hex[:24], "filename": att["name"], "mime": att["mime"], "data": att["data"],
        "purpose": request.form.get("purpose", "user_data"), "created_at": int(time.time()),
    }
    with OPENAI_FILES_LOCK:
        OPENAI_FILES[rec["id"]] = rec
    return jsonify(_openai_file_object(rec)), 200


@app.route("/v1/files", methods=["GET"])
@app.route("/files", methods=["GET"])
def openai_list_files():
    bad = _openai_auth_error()
    if bad:
        return bad
    with OPENAI_FILES_LOCK:
        data = [_openai_file_object(r) for r in OPENAI_FILES.values()]
    return jsonify({"object": "list", "data": data}), 200


@app.route("/v1/files/<file_id>", methods=["GET", "DELETE"])
@app.route("/files/<file_id>", methods=["GET", "DELETE"])
def openai_file_detail(file_id: str):
    bad = _openai_auth_error()
    if bad:
        return bad
    with OPENAI_FILES_LOCK:
        rec = OPENAI_FILES.pop(file_id, None) if request.method == "DELETE" else OPENAI_FILES.get(file_id)
    if not rec:
        return _openai_error(f"No such file: '{file_id}'.", 404, "invalid_request_error", "file_not_found")
    if request.method == "DELETE":
        return jsonify({"id": file_id, "object": "file", "deleted": True}), 200
    return jsonify(_openai_file_object(rec)), 200


@app.route("/v1/files/<file_id>/content", methods=["GET"])
@app.route("/files/<file_id>/content", methods=["GET"])
def openai_file_content(file_id: str):
    bad = _openai_auth_error()
    if bad:
        return bad
    with OPENAI_FILES_LOCK:
        rec = OPENAI_FILES.get(file_id)
    if not rec:
        return _openai_error(f"No such file: '{file_id}'.", 404, "invalid_request_error", "file_not_found")
    return Response(rec["data"], mimetype=rec["mime"])


if __name__ == "__main__":
    print(f"OpenAI-compatible API available at http://localhost:{FLASK_PORT}/v1 (chat/completions, completions, models)")
    threading.Thread(target=background_startup_login, daemon=True).start()

    print(f"Flask API running on http://localhost:{FLASK_PORT}")
    print(f"Remote Desktop Control view available at http://localhost:{FLASK_PORT}/")
    print(f"WebSocket video & input stream serving on ws://localhost:{WS_PORT}/ws")
    app.run(host="0.0.0.0", port=FLASK_PORT, threaded=True)