"""Server-wide settings that must survive an index rebuild.

They live in `data/settings.json` (0600) rather than in `index.db`: the index is derived data
and may be dropped at any time, while "keep deleted notes for 7 days" is a decision an
administrator made and must not disappear with the index. The file is written atomically and
read through a small mtime-keyed cache, so the background purge loop and the admin endpoint
see the same values without a database round-trip.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import suppress
from pathlib import Path

from . import file_ops

DEFAULT_TRASH_RETENTION_DAYS = 7
MAX_TRASH_RETENTION_DAYS = 365

DEFAULTS: dict[str, int] = {"trash_retention_days": DEFAULT_TRASH_RETENTION_DAYS}

_lock = threading.Lock()
_cache: dict[str, int] | None = None
_cache_mtime: float | None = None


def path() -> Path:
    return file_ops.DATA_DIR / "settings.json"


def normalise(raw: dict) -> dict[str, int]:
    """Clamp and type-check every known key; unknown keys are dropped."""
    try:
        days = int(raw.get("trash_retention_days", DEFAULT_TRASH_RETENTION_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_TRASH_RETENTION_DAYS
    days = max(0, min(MAX_TRASH_RETENTION_DAYS, days))
    return {"trash_retention_days": days}


def load() -> dict[str, int]:
    """Current settings; a missing or unreadable file means the defaults."""
    global _cache, _cache_mtime
    target = path()
    try:
        mtime = target.stat().st_mtime
    except OSError:
        return dict(DEFAULTS)
    with _lock:
        if _cache is not None and _cache_mtime == mtime:
            return dict(_cache)
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        _cache = normalise(raw if isinstance(raw, dict) else {})
        _cache_mtime = mtime
        return dict(_cache)


def update(**changes: int) -> dict[str, int]:
    global _cache, _cache_mtime
    merged = normalise({**load(), **changes})
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(merged, handle)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise
    with _lock:
        _cache = dict(merged)
        _cache_mtime = target.stat().st_mtime
    return merged
