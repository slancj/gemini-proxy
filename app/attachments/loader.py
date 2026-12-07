"""Attachment decoding, SSRF-safe remote fetching, and payload parsing."""

from __future__ import annotations

import base64
import ipaddress
import mimetypes
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from app.config import settings

_DATA_URI_RE = re.compile(r"^data:([^;,]*)((?:;[^;,]*)*),(.*)$", re.DOTALL)


@dataclass
class Attachment:
    """Normalized in-memory attachment ready for upload."""

    name: str
    mime: str
    data: bytes


def decode_base64(payload: str) -> bytes:
    """Decodes standard or URL-safe base64 with tolerant whitespace/padding."""
    cleaned = re.sub(r"\s+", "", payload or "").replace("-", "+").replace("_", "/")
    cleaned += "=" * (-len(cleaned) % 4)
    try:
        return base64.b64decode(cleaned)
    except Exception as exc:
        raise ValueError("Invalid base64 data in attachment.") from exc


def decode_data_uri(uri: str) -> tuple[bytes, str]:
    """Decodes a `data:` URI into `(bytes, mime_type)`."""
    match = _DATA_URI_RE.match(uri.strip())
    if not match:
        raise ValueError("Malformed data URI in attachment.")
    mime = match.group(1) or "application/octet-stream"
    if ";base64" in match.group(2):
        return decode_base64(match.group(3)), mime
    return urllib.parse.unquote_to_bytes(match.group(3)), mime


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_remote_attachment(url: str) -> tuple[bytes, str]:
    """Downloads an http(s) attachment while blocking private/loopback targets and redirects."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Unsupported attachment URL: {url[:80]}")

    try:
        infos = socket.getaddrinfo(
            parsed.hostname,
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve attachment host: {parsed.hostname}") from exc

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError("Attachment URLs pointing at private or local addresses are not allowed.")

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with opener.open(req, timeout=20) as resp:
            data = resp.read(settings.max_attachment_bytes + 1)
            mime = resp.headers.get_content_type()
    except urllib.error.HTTPError as exc:
        raise ValueError(f"Failed to download attachment ({exc.code}): {url[:80]}") from exc
    except Exception as exc:
        raise ValueError(f"Failed to download attachment: {exc}") from exc

    return data, mime


def make_attachment(
    data: bytes,
    mime: str | None,
    name: str | None,
    index: int = 1,
    stem: str = "file",
) -> Attachment:
    """Validates size/non-emptiness and normalizes filename and MIME type."""
    if not data:
        raise ValueError("Attachment is empty.")
    if len(data) > settings.max_attachment_bytes:
        limit_mb = settings.max_attachment_bytes // (1024 * 1024)
        raise ValueError(f"Attachment exceeds the {limit_mb} MB limit.")

    clean_mime = (mime or "").split(";")[0].strip() or (
        mimetypes.guess_type(name or "")[0] or "application/octet-stream"
    )
    if not name:
        name = f"{stem}-{index}{mimetypes.guess_extension(clean_mime) or ''}"
    return Attachment(
        name=os.path.basename(name) or f"{stem}-{index}",
        mime=clean_mime,
        data=data,
    )


def load_attachment(
    source: str,
    name: str | None = None,
    mime: str | None = None,
    index: int = 1,
    stem: str = "file",
) -> Attachment:
    """Loads an attachment from a `data:` URI, `http(s)://` URL, or raw base64 string."""
    cleaned = (source or "").strip()
    if not cleaned:
        raise ValueError("Attachment has no data.")
    if cleaned.startswith("data:"):
        data, detected = decode_data_uri(cleaned)
    elif "://" in cleaned[:20]:
        data, detected = fetch_remote_attachment(cleaned)
        if not name:
            name = os.path.basename(urllib.parse.urlparse(cleaned).path) or None
    else:
        data, detected = decode_base64(cleaned), "application/octet-stream"
    return make_attachment(data, mime or detected, name, index, stem)


def parse_files_payload(raw_files) -> list[Attachment]:
    """Parses the `files` array accepted by `/search`."""
    if not raw_files:
        return []
    if not isinstance(raw_files, list):
        raise ValueError("'files' must be an array.")
    if len(raw_files) > settings.max_attachments:
        raise ValueError(f"At most {settings.max_attachments} files are allowed per request.")

    out: list[Attachment] = []
    for idx, entry in enumerate(raw_files, 1):
        if isinstance(entry, str):
            entry = {"data": entry}
        if not isinstance(entry, dict):
            raise ValueError("Each entry in 'files' must be an object or string.")
        source = entry.get("data") or entry.get("url") or entry.get("file_data") or ""
        out.append(
            load_attachment(
                source,
                name=entry.get("name") or entry.get("filename"),
                mime=entry.get("type") or entry.get("mime"),
                index=idx,
            )
        )
    return out
