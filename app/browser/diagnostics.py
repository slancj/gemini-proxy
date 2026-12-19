"""Optional failure diagnostic snapshot writer (HTML + metadata + screenshot)."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from app.config import settings


async def capture_failure_snapshot(
    page: Any,
    reason: str,
    slot_id: int | None = None,
    extra: dict[str, Any] | None = None,
) -> Path | None:
    """Saves truncated DOM HTML, metadata, and optional PNG screenshot when `DEBUG_SNAPSHOT_DIR` is set."""
    out_dir = settings.debug_snapshot_dir
    if not out_dir or page is None:
        return None
    try:
        if hasattr(page, "is_closed") and page.is_closed():
            return None
        target_dir = Path(out_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        safe_reason = re.sub(r"[^a-zA-Z0-9_-]+", "_", reason or "error").strip("_")[:48] or "error"
        stamp = f"{int(time.time() * 1000)}-s{slot_id or 0}-{safe_reason}"

        meta: dict[str, Any] = {
            "reason": reason,
            "slot_id": slot_id,
            "url": getattr(page, "url", ""),
            "timestamp": time.time(),
            **(extra or {}),
        }
        (target_dir / f"{stamp}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

        try:
            html = await page.content()
            if isinstance(html, str):
                (target_dir / f"{stamp}.html").write_text(html[:500_000], encoding="utf-8")
        except Exception:
            pass

        try:
            await page.screenshot(path=str(target_dir / f"{stamp}.png"), full_page=False, timeout=5000)
        except Exception:
            pass

        return target_dir / f"{stamp}.json"
    except Exception:
        return None
