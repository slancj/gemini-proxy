"""Tests for attachment decoding and SSRF protections."""

import base64
import pytest

from app.attachments.loader import decode_base64, decode_data_uri, load_attachment


def test_decode_data_uri_base64():
    raw = b"hello world"
    uri = "data:text/plain;base64," + base64.b64encode(raw).decode("ascii")
    data, mime = decode_data_uri(uri)
    assert data == raw
    assert mime == "text/plain"


def test_decode_base64_urlsafe():
    raw = b"\xfb\xff\x00\x01"
    encoded = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    assert decode_base64(encoded) == raw


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/secret",
        "http://localhost:5000/health",
        "http://192.168.10.1/admin",
        "ftp://example.com/file.txt",
    ],
)
def test_ssrf_blocks_private_and_unsupported_urls(url: str):
    with pytest.raises(ValueError):
        load_attachment(url)
