"""Local storage safety policy. No upstream calls or global database changes."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from logging.handlers import RotatingFileHandler

ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 * 1024
GIB = 1024 * MIB
SNAPSHOT_MAX_AGE_DAYS = 7
SNAPSHOT_RETENTION_DAYS = 14
SNAPSHOT_MAX_ROWS = 2048
SNAPSHOT_MAX_BYTES = 256 * 1024
SNAPSHOT_DELETE_BATCH = 500
SNAPSHOT_REAP_INTERVAL = 3600
IMAGE_CACHE_BUDGET = 512 * MIB
LOG_MAX_BYTES = 10 * MIB
LOG_BACKUPS = 3
STATUS_PATH = ROOT / "data" / "storage-governance.json"
LOG = logging.getLogger(__name__)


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
            "minimum_free_percent": 5,
            "image_cache_budget_bytes": IMAGE_CACHE_BUDGET,
            "log_max_bytes": LOG_MAX_BYTES, "log_backups": LOG_BACKUPS}

def _reparse(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 1024)


def directory_usage(path: Path, *, limit=50000, seconds=2.0) -> dict:
    """Bounded scan, never follow symlinks/junctions or read file contents."""
    total = files = visited = 0
    pending = [Path(path)]
    deadline = time.monotonic() + seconds
    complete = True
    try:
        while pending:
            current = pending.pop()
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                complete = False
                continue
            if _reparse(info):
                complete = False
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
                files += 1
                continue
            if not stat.S_ISDIR(info.st_mode):
                continue
            with os.scandir(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited > limit or time.monotonic() >= deadline:
                        return {"bytes": total, "files": files, "complete": False}
                    try:
                        item = entry.stat(follow_symlinks=False)
                        if _reparse(item):
                            complete = False
                        elif stat.S_ISDIR(item.st_mode):
                            pending.append(Path(entry.path))
                        elif stat.S_ISREG(item.st_mode):
                            total += item.st_size
                            files += 1
                    except OSError:
                        complete = False
    except OSError:
        complete = False
    return {"bytes": total, "files": files, "complete": complete}


def enough_update_space(path: Path, required: int) -> bool:
    volume = disk_state(path)
    return volume["state"] == "ok" and volume["free"] >= volume["reserve"] + max(0, required)


def configure_runtime_logging(role: str) -> None:
    """Only entrypoints call this; preserve the legacy stderr fallback on failure."""
    if role not in {"main_api", "lanzou_monitor"}:
        raise ValueError("invalid logging role")
    try:
        path = ROOT / "logs" / (role + ".runtime.log")
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES,
                                      backupCount=LOG_BACKUPS, encoding="utf-8")
        logging.basicConfig(level=logging.INFO, force=True, handlers=[handler],
                            format="%(asctime)s [%(levelname)s] %(name)s - %(message)s")
    except OSError:
        logging.basicConfig(level=logging.INFO)
        LOG.warning("runtime log rotation unavailable")


def reap_obsolete_parts(home: Path, current: Path, now=None) -> dict:
    """Only the updater owner calls this before downloading a verified target."""
    now = time.time() if now is None else now
    removed = reclaimed = 0
    try:
        for index, folder in enumerate(home.iterdir()):
            if removed >= 20 or index >= 5000:
                break
            match = re.fullmatch(r"release-[0-9]+-([0-9a-f]{12})", folder.name)
            if not match or folder == current:
                continue
            info = folder.lstat()
            if _reparse(info) or not stat.S_ISDIR(info.st_mode):
                continue
            part = folder / ("LOLDataSystem-full-bug-repair-safe-deploy-" +
                             match.group(1) + "-py311-py314-winps51-v3.zip.part")
            try:
                item = part.lstat()
                if (_reparse(item) or not stat.S_ISREG(item.st_mode)
                        or now - item.st_mtime < 14 * 86400):
                    continue
                part.unlink()
                removed += 1
                reclaimed += item.st_size
            except OSError:
                continue
    except OSError:
        pass
    return {"files": removed, "bytes": reclaimed}


def reap_snapshot_quarantine(root: Path, now=None) -> dict:
    """Retain normal snapshots, metadata and incompatible schema files."""
    now = time.time() if now is None else now
    removed = reclaimed = 0
    try:
        if _reparse(root.lstat()):
            return {"files": 0, "bytes": 0}
        for index, path in enumerate(root.iterdir()):
            if removed >= 100 or index >= 5000:
                break
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.bad\.[0-9]{8}T[0-9]{12}Z\.json", path.name):
                continue
            try:
                item = path.lstat()
                if (_reparse(item) or not stat.S_ISREG(item.st_mode)
                        or now - item.st_mtime < 14 * 86400):
                    continue
                path.unlink()
                removed += 1
                reclaimed += item.st_size
            except OSError:
                continue
    except OSError:
        pass
    return {"files": removed, "bytes": reclaimed}


def update_home() -> Path:
    return Path(os.getenv("LOLAPI_UPDATE_HOME") or
                (Path(os.getenv("PROGRAMDATA") or ROOT.parent) / "LOLDataSystem" / "updates")).resolve()


def inventory() -> dict:
    risk = Path(os.getenv("CONTACT_RISK_DB_PATH") or ROOT / "data" / "contact_risk.db")
    quality = ROOT / "data" / "service-quality.db"
    paths = {
        "image_cache": Path(os.getenv("IMAGE_ASSET_CACHE_DIR") or ROOT / "data" / "image-cache"),
        "upstream_snapshots": Path(os.getenv("UPSTREAM_SNAPSHOT_DIR") or ROOT / "data" / "upstream_snapshots"),
        "logs": ROOT / "logs",
        "updates": update_home(),
        "deployment_backups": ROOT.parent / (ROOT.name + ".deploy-backups"),
        "diagnostics": ROOT / "diagnostics",
    }
    result = {key: {**directory_usage(path), "volume": disk_state(path)}
              for key, path in paths.items()}
    for label, path in (("service_quality", quality), ("contact_risk", risk)):
        items = [directory_usage(Path(str(path) + suffix)) for suffix in ("", "-wal", "-shm")]
        result[label] = {"bytes": sum(x["bytes"] for x in items),
                         "files": sum(x["files"] for x in items),
                         "complete": all(x["complete"] for x in items),
                         "volume": disk_state(path)}
    return result


def read_status(path=None) -> dict:
    path = STATUS_PATH if path is None else Path(path)
    try:
        if path.stat().st_size > 512 * 1024:
            raise ValueError("oversized status")
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("invalid status")
        age = max(0, int(time.time()) - int(state["timestamp"]))
        state["age_seconds"] = age
        state["state"] = "stale" if age > 900 else "ok"
        state["policy"] = policy()
        return state
    except (OSError, ValueError, TypeError, KeyError):
        return {"state": "unavailable", "policy": policy()}


def _write_status(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(state, ensure_ascii=True, default=str), encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class StorageWorker:
    """One API-owned background maintenance loop; no database/server global mutation."""
    def __init__(self, context, *, path=None, build=None):
        self.context = context
        self.build = build if isinstance(build, str) and re.fullmatch(r'[0-9a-f]{40}', build) else 'unknown'
        self.path = STATUS_PATH if path is None else Path(path)
        self.stop_event = threading.Event()
        self.thread = None
        self.next_reap = 0.0
        self.last_reap = {"state": "not_run"}
        self.history = []

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="storage-governance", daemon=True)
            self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=3)

    @staticmethod
    def _read(method):
        try:
            return method()
        except Exception as exc:
            return {"state": "unavailable", "error": type(exc).__name__}

    def collect(self):
        now = int(time.time())
        db = self.context.db
        snapshot = {"state": "unavailable"}
        binlog = {"state": "unavailable"}
        if db is not None:
            if time.monotonic() >= self.next_reap:
                self.last_reap = self._read(db.reap_cross_snapshots)
                self.next_reap = time.monotonic() + (
                    300 if self.last_reap.get("backlog") else SNAPSHOT_REAP_INTERVAL)
            snapshot = self._read(db.snapshot_storage_status)
            binlog = self._read(db.binlog_storage_status)
        image_reap = self._read(self.context.image_asset_cache.store.reap)
        quarantine = self._read(lambda: reap_snapshot_quarantine(self.context.upstream_snapshot_store.root))
        assets = inventory()
        point = {"hour": now // 3600 * 3600,
                 "project_volume_free": disk_state(ROOT)["free"],
                 "assets": {key: item["bytes"] for key, item in assets.items() if item["complete"]},
                 "snapshot_data_bytes": snapshot.get("data_bytes"),
                 "binlog_bytes": binlog.get("bytes")}
        self.history = [item for item in self.history if item["hour"] != point["hour"]][-167:] + [point]
        return {"timestamp": now, "build": self.build, "assets": assets, "snapshot": snapshot, "binlog": binlog,
                "last_reap": self.last_reap, "image_reap": image_reap, "quarantine_reap": quarantine,
                "history": self.history,
                "project_volume": disk_state(ROOT)}

    def _run(self):
        previous = read_status(self.path)
        history = previous.get("history")
        if isinstance(history, list):
            self.history = [item for item in history[-168:]
                            if isinstance(item, dict) and isinstance(item.get("hour"), int)]
        # Do not block startup or make a preflight depend on maintenance.
        if self.stop_event.wait(60):
            return
        while not self.stop_event.is_set():
            try:
                state = self.collect()
                if not self.stop_event.is_set():
                    _write_status(self.path, state)
            except Exception as exc:
                LOG.warning("storage governance unavailable: %s", type(exc).__name__)
            if self.stop_event.wait(300):
                break
