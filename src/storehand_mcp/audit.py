"""Append-only JSONL audit log of every write-tool attempt.

One line per event: preview, refused, confirmed, success, error. Entries hold
IDs, amounts and outcomes only. Never secrets, never customer names or emails.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("storehand.audit")
_lock = threading.Lock()

_FORBIDDEN_KEYS = {"email", "customer", "name_of_customer", "token", "access_token", "secret"}


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if k.lower() not in _FORBIDDEN_KEYS}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def record(path: str, *, tool: str, event: str, **fields: Any) -> None:
    entry = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "tool": tool,
        "event": event,
        **_scrub(fields),
    }
    line = json.dumps(entry, default=str, ensure_ascii=False)
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with _lock, Path(path).open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as exc:  # never let audit problems hide the real result
        log.error("could not write audit log %s: %s", path, exc)
