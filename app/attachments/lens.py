"""Direct Google Lens `/v1/crupload` protobuf uploader + native file chooser fallback."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import random
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image

from app.attachments.loader import Attachment, decode_base64
from app.config import settings

if TYPE_CHECKING:
    from patchright.async_api import Page

LENS_API_BASE = "https://lensfrontend-pa.clients6.google.com"
LENS_API_KEY = "AIzaSyBwQcjgmXUAsw5r4FZXO5t8_EZ_aUm_TGE"


def pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def pb_var(field: int, n: int) -> bytes:
    return pb_varint(field << 3) + pb_varint(n)


def pb_bytes(field: int, b: bytes) -> bytes:
    return pb_varint(field << 3 | 2) + pb_varint(len(b)) + b


def pb_str(field: int, s: str) -> bytes:
    return pb_bytes(field, s.encode("utf-8"))


def pb_decode(b: bytes) -> list[tuple[int, int, bytes | int]] | None:
    """Minimal protobuf decoder returning `[(field, wire_type, value)]` or `None`."""
    out: list[tuple[int, int, bytes | int]] = []
    i = 0

    def read_varint(pos: int) -> tuple[int, int]:
        val = shift = 0
        while True:
            byte = b[pos]
            pos += 1
            val |= (byte & 0x7F) << shift
            if not (byte & 0x80):
                return val, pos
            shift += 7

    try:
        while i < len(b):
            key, i = read_varint(i)
            field, wire = key >> 3, key & 7
            if field == 0:
                return None
            if wire == 0:
                val, i = read_varint(i)
            elif wire == 1:
                val, i = b[i : i + 8], i + 8
            elif wire == 5:
                val, i = b[i : i + 4], i + 4
            elif wire == 2:
                length, i = read_varint(i)
                if i + length > len(b):
                    return None
                val, i = b[i : i + length], i + length
            else:
                return None
            out.append((field, wire, val))
    except IndexError:
        return None
    return out


def pb_find(items: list | None, path: list[int]):
    """Traverses nested protobuf fields by tag path."""
    for field, _wire, value in items or []:
        if field == path[0]:
            if len(path) == 1:
                return value
            if isinstance(value, bytes):
                found = pb_find(pb_decode(value), path[1:])
                if found is not None:
                    return found
    return None


def prepare_lens_jpeg(att: Attachment) -> bytes:
    """Flattens alpha, caps dimensions, and encodes an attachment as JPEG."""
    img = Image.open(io.BytesIO(att.data))
    w, h = img.size
    if w * h > settings.lens_max_image_pixels:
        raise ValueError(
            f"Image dimensions ({w}x{h}) exceed the {settings.lens_max_image_pixels:,} pixel limit."
        )
    img.load()
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    img.thumbnail((settings.lens_max_image_side, settings.lens_max_image_side))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


LENS_FETCH_JS = r"""
async ([method, url, bodyB64, apiKey]) => {
    try {
        const origin = "https://www.google.com";
        const cookies = {};
        document.cookie.split("; ").forEach(c => {
            const i = c.indexOf("=");
            if (i > 0) cookies[c.slice(0, i)] = c.slice(i + 1);
        });
        const ts = Math.floor(Date.now() / 1000);
        const sha1 = async (s) => Array.from(new Uint8Array(
            await crypto.subtle.digest("SHA-1", new TextEncoder().encode(s))
        )).map(b => b.toString(16).padStart(2, "0")).join("");

        const parts = [];
        for (const [scheme, name] of [
            ["SAPISIDHASH", "SAPISID"],
            ["SAPISID1PHASH", "__Secure-1PAPISID"],
            ["SAPISID3PHASH", "__Secure-3PAPISID"]
        ]) {
            if (cookies[name]) {
                parts.push(`${scheme} ${ts}_${await sha1(`${ts} ${cookies[name]} ${origin}`)}`);
            }
        }
        if (!parts.length) return { ok: false, reason: "not_signed_in" };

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
        const resp = await fetch(url, init);
        return { ok: resp.ok, status: resp.status, text: await resp.text() };
    } catch (e) {
        return { ok: false, reason: "exception", error: String(e) };
    }
}
"""


async def _lens_fetch(page: Page, method: str, path: str, body: bytes | None = None) -> dict:
    body_b64 = base64.b64encode(body).decode("ascii") if body else None
    return (
        await page.evaluate(
            LENS_FETCH_JS,
            [method, LENS_API_BASE + path, body_b64, settings.lens_api_key or LENS_API_KEY],
        )
        or {}
    )


async def lens_upload_image(page: Page, att: Attachment) -> tuple[str, str]:
    """Uploads one image directly to Lens' `/v1/crupload` and returns `(vsrid, gsessionid)`."""
    jpeg = await asyncio.to_thread(prepare_lens_jpeg, att)

    sess = await _lens_fetch(page, "GET", "/v1/gsessionid")
    if not sess.get("ok"):
        raise RuntimeError(f"gsessionid failed: {sess.get('reason') or sess.get('status')}")

    sess_json = json.loads(sess["text"])
    routing = sess_json["routingInfo"]
    token = routing["multimodalUnderstandingLroToken"]

    routing_pb = (
        pb_str(4, routing["cell"])
        + pb_var(5, int(routing["task"]))
        + pb_bytes(8, pb_str(1, token["id"]) + pb_bytes(2, pb_str(1, token["backend"]["bnsAddress"])))
    )
    r1 = random.getrandbits(64)
    uid16 = os.urandom(16)
    now_us = int(time.time() * 1_000_000)
    mime = att.mime if att.mime.startswith("image/") else "image/jpeg"

    def meta(routing_bytes: bytes) -> bytes:
        return (
            pb_var(1, r1)
            + pb_var(2, 1)
            + pb_var(3, 1)
            + pb_bytes(4, uid16)
            + pb_bytes(6, routing_bytes)
            + pb_var(7, now_us)
            + pb_var(10, 0)
            + pb_str(13, mime)
        )

    context = (
        pb_var(1, 3)
        + pb_var(2, 38)
        + pb_bytes(
            4,
            pb_str(1, settings.lens_locale)
            + pb_str(2, settings.lens_region)
            + pb_str(3, settings.lens_timezone),
        )
    )
    body = pb_bytes(
        1,
        pb_bytes(1, pb_bytes(3, meta(routing_pb)) + pb_bytes(4, context))
        + pb_bytes(3, pb_bytes(1, pb_bytes(1, jpeg)) + pb_bytes(3, pb_bytes(6, pb_var(1, 1))))
        + pb_bytes(4, b""),
    )

    upload_path = "/v1/crupload?gsessionid=" + urllib.parse.quote(sess_json["sessionId"])
    up = await _lens_fetch(page, "POST", upload_path, body)
    if not up.get("ok"):
        raise RuntimeError(f"crupload failed: {up.get('reason') or up.get('status')}")

    resp = pb_decode(decode_base64(up["text"]))
    new_gsid = pb_find(resp, [2, 7, 2])
    new_routing = pb_find(resp, [2, 7, 6])
    if not isinstance(new_gsid, bytes) or not isinstance(new_routing, bytes):
        raise RuntimeError("Unexpected crupload response format")

    vsrid = base64.urlsafe_b64encode(meta(new_routing)).rstrip(b"=").decode("ascii")
    return vsrid, new_gsid.decode("ascii")


async def attach_files_to_page(page: Page, files: list[Attachment]) -> str | None:
    """Attaches files via Patchright's native `expect_file_chooser()`."""
    with tempfile.TemporaryDirectory(prefix="gemini-proxy-") as tmpdir:
        tmp_paths: list[str] = []
        for idx, att in enumerate(files):
            safe_name = f"{idx}-{Path(att.name).name}"
            file_path = Path(tmpdir) / safe_name
            file_path.write_bytes(att.data)
            tmp_paths.append(str(file_path))

        async def _find_visible(loc) -> object | None:
            for i in range(await loc.count()):
                cand = loc.nth(i)
                if await cand.is_visible():
                    return cand
            return None

        for path in tmp_paths:
            try:
                for sel in (
                    "button[aria-label*='Stay signed out']",
                    "button[aria-label*='Dismiss']",
                ):
                    dlg_btn = await _find_visible(page.locator(sel))
                    if dlg_btn is not None:
                        await dlg_btn.click(timeout=1500)
                        await asyncio.sleep(0.2)
                        break

                add_items = page.locator(
                    "button[aria-label='Add files'], [role='menuitem'][aria-label='Add files'], [role='menuitem']:has-text('Add files')"
                )
                plus_btns = page.locator("button[aria-label*='dd files,'], [aria-label*='dd files,']")

                async def _is_expanded(btn) -> bool:
                    try:
                        return (await btn.get_attribute("aria-expanded")) == "true"
                    except Exception:
                        return False

                async def _open_add_files_menu() -> object | None:
                    """Opens the plus menu and returns a visible 'Add files' item.

                    Never re-clicks the plus button while the menu reports
                    expanded=true (that would toggle it closed and was a source
                    of intermittent attach failures).
                    """
                    for attempt in range(3):
                        btn = await _find_visible(plus_btns)
                        if btn is not None:
                            if await _is_expanded(btn):
                                item = await _find_visible(add_items)
                                if item is not None:
                                    return item
                                await page.mouse.click(600, 10)
                                await asyncio.sleep(0.4)
                                btn = await _find_visible(plus_btns)
                            if btn is not None:
                                try:
                                    await btn.click(timeout=5000)
                                except Exception:
                                    pass
                                # The menu can take a few seconds to render.
                                for _ in range(25):
                                    item = await _find_visible(add_items)
                                    if item is not None:
                                        return item
                                    await asyncio.sleep(0.2)
                        if attempt < 2:
                            await asyncio.sleep(0.8)
                    return None

                visible_add = await _open_add_files_menu()
                if visible_add is None:
                    # Stale page state can leave the menu inert; a reload
                    # reinitializes the composer handlers. Nothing has been
                    # typed yet at this point, so it is safe.
                    try:
                        await page.reload(wait_until="domcontentloaded")
                        await asyncio.sleep(0.8)
                    except Exception:
                        pass
                    visible_add = await _open_add_files_menu()

                if visible_add is None:
                    visible_labels = await page.evaluate(
                        "() => Array.from(document.querySelectorAll('[aria-label]')).filter(e => e.offsetParent !== null).map(e => e.getAttribute('aria-label')).slice(0, 20)"
                    )
                    return f"Could not attach file '{Path(path).name}': 'Add files' menu item did not become visible (visible={visible_labels})"

                async with page.expect_file_chooser(timeout=5000) as fc_info:
                    await visible_add.click()
                chooser = await fc_info.value
                await chooser.set_files(path)
                await asyncio.sleep(settings.file_upload_settle)
            except Exception as exc:
                visible_labels = await page.evaluate(
                    "() => Array.from(document.querySelectorAll('[aria-label]')).filter(e => e.offsetParent !== null).map(e => e.getAttribute('aria-label')).slice(0, 20)"
                )
                return f"Could not attach file '{Path(path).name}': {exc} (visible={visible_labels})"
    return None
