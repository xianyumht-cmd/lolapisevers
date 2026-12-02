"""Local storage safety policy. No upstream calls or global database changes."""
from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 * 1024
GIB = 1024 * MIB
SNAPSHOT_MAX_AGE_DAYS = 7
SNAPSHOT_RETENTION_DAYS = 14
SNAPSHOT_MAX_ROWS = 2048
SNAPSHOT_MAX_BYTES = 256 * 1024
SNAPSHOT_DELETE_BATCH = 500
SNAPSHOT_REAP_INTERVAL = 3600


def disk_state(path: Path) -> dict:
    """Measure the actual containing volume, without creating directories."""
    path = Path(path)
    try:
        while not path.exists() and path.parent != path:
            path = path.parent
        usage = shutil.disk_usage(path)
        reserve = max(2 * GIB, usage.total // 20)
        return {"total": usage.total, "free": usage.free, "reserve": reserve,
                "state": "critical" if usage.free < 512 * MIB else
                "pressure" if usage.free < reserve else "ok"}
    except OSError:
        return {"total": None, "free": None, "reserve": None, "state": "unknown"}


def optional_writes_allowed(path: Path = ROOT) -> bool:
    return disk_state(path)["state"] == "ok"


def snapshot_is_current(value, now=None) -> bool:
    """MySQL historical DATETIME is local wall time; reject unknown/future dates."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return False
    if not isinstance(value, datetime) or value.tzinfo is not None:
        return False
    now = datetime.now() if now is None else now
    return now - timedelta(days=SNAPSHOT_MAX_AGE_DAYS) <= value <= now


def policy() -> dict:
    return {"snapshot_max_age_days": SNAPSHOT_MAX_AGE_DAYS,
            "snapshot_retention_days": SNAPSHOT_RETENTION_DAYS,
            "snapshot_max_rows": SNAPSHOT_MAX_ROWS,
            "snapshot_max_payload_bytes": SNAPSHOT_MAX_BYTES,
            "snapshot_batch": SNAPSHOT_DELETE_BATCH,
            "snapshot_interval_seconds": SNAPSHOT_REAP_INTERVAL,
            "minimum_free_bytes": 2 * GIB,
            "minimum_free_percent": 5}
