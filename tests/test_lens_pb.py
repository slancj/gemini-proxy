"""Tests for minimal protobuf encoding/decoding used by Google Lens upload."""

from app.attachments.lens import pb_bytes, pb_decode, pb_find, pb_str, pb_var


def test_protobuf_roundtrip_and_find():
    nested = pb_bytes(2, pb_bytes(7, pb_str(2, "gsid-123") + pb_bytes(6, b"\x01\x02\x03")) + pb_var(1, 42))
    decoded = pb_decode(nested)
    assert decoded is not None
    assert pb_find(decoded, [2, 7, 2]) == b"gsid-123"
    assert pb_find(decoded, [2, 7, 6]) == b"\x01\x02\x03"
    assert pb_find(decoded, [2, 1]) == 42
    assert pb_find(decoded, [9, 9]) is None
