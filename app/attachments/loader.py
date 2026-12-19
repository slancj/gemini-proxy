"""Attachment decoding, SSRF-safe remote fetching, and payload parsing."""

from __future__ import annotations

import base64
import http.client
import ipaddress
import mimetypes
import os
import re
import socket
import ssl
import urllib.parse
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


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects to a pre-validated IP while keeping TLS SNI and cert verification on `server_hostname`."""

    def __init__(self, target_ip: str, server_hostname: str, port: int, timeout: float = 20.0) -> None:
        super().__init__(server_hostname, port=port, timeout=timeout, context=ssl.create_default_context())
        self._target_ip = target_ip
        self._server_hostname = server_hostname

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._target_ip, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._server_hostname)


def _resolve_global_ip(hostname: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve attachment host: {hostname}") from exc
    if not infos:
        raise ValueError(f"Could not resolve attachment host: {hostname}")
    chosen_ip: str | None = None
    for info in infos:
        raw_ip = info[4][0]
        ip = ipaddress.ip_address(raw_ip)
        check_ip = getattr(ip, "ipv4_mapped", None) or ip
        if not check_ip.is_global:
            raise ValueError("Attachment URLs pointing at private or local addresses are not allowed.")
        if chosen_ip is None:
            chosen_ip = raw_ip
    assert chosen_ip is not None
    return chosen_ip


def fetch_remote_attachment(url: str) -> tuple[bytes, str]:
    """Downloads an http(s) attachment using a single pinned global IP (no DNS rebinding or redirects)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Unsupported attachment URL: {url[:80]}")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    target_ip = _resolve_global_ip(parsed.hostname, port)

    default_port = 443 if parsed.scheme == "https" else 80
    host_header = parsed.hostname if ":" not in parsed.hostname else f"[{parsed.hostname}]"
    if port != default_port:
        host_header = f"{host_header}:{port}"
    path = urllib.parse.urlunparse(("", "", parsed.path or "/", parsed.params, parsed.query, ""))

    conn: http.client.HTTPConnection | None = None
    try:
        if parsed.scheme == "https":
            conn = _PinnedHTTPSConnection(target_ip, parsed.hostname, port, timeout=20.0)
        else:
            conn = http.client.HTTPConnection(target_ip, port=port, timeout=20.0)
        conn.request("GET", path, headers={"Host": host_header, "User-Agent": "Mozilla/5.0", "Connection": "close"})
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            raise ValueError(f"Redirects are not allowed for attachment URLs ({resp.status}).")
        if resp.status >= 400:
            raise ValueError(f"Failed to download attachment ({resp.status}): {url[:80]}")
        data = resp.read(settings.max_attachment_bytes + 1)
        mime = resp.headers.get_content_type()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Failed to download attachment: {exc}") from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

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
