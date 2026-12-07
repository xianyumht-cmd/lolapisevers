"""Passive, bounded query quality telemetry. No payloads or network probes."""
from __future__ import annotations

import asyncio
import bisect
import functools
import inspect
import json
import logging
import math
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import asynccontextmanager, closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

from core.storage_paths import LOCAL_DATA
from services.storage_governance import MIB, disk_state

DB_PATH = LOCAL_DATA / "service-quality.db"
LOG = logging.getLogger(__name__)
FEATURES = frozenset({"battle", "shard", "aram", "lolban", "dynamic", "scammer", "peer", "unknown"})
ROUTES = {
    ("GET", "/cross_query"): "battle",
    ("GET", "/shard_query"): "shard",
    ("GET", "/aram_augments"): "aram",
    ("GET", "/lolban"): "lolban",
    ("GET", "/api/v2/lolban"): "lolban",
    ("POST", "/api/v1/groupguard/query"): "unknown",
    ("POST", "/api/v1/query"): "unknown",
}
STAGES = frozenset({
    "query_data", "queue", "so1_auth", "so1_query", "so1_account",
    "upstream", "provider_http", "provider_attempt", "parse", "snapshot",
    "image_prepare", "render", "asset_prepare", "encode", "delivery_prepare",
})
OUTCOMES = frozenset({"success", "empty", "degraded", "failed", "invalid",
                      "cancelled", "unknown", "completed", "shared", "rejected"})
LIMITS = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000,
          10000, 20000, 30000, 60000, 120000, 300000)
RESOLUTIONS = ((60, 30), (3600, 90), (86400, 365))
WINDOWS = {"1h": (3600, 60), "24h": (86400, 60), "7d": (604800, 3600),
           "30d": (2592000, 3600), "365d": (31536000, 86400)}
MAX_SPANS = 96
MAX_QUEUE = 2048
MAX_DETAIL_BYTES = 64 * 1024
_BUILD_RE = re.compile(r"[0-9a-f]{40}\Z")
_SLOT_RE = re.compile(r"(?:slot|provider)-[0-9]{1,3}\Z")
_SOURCE_FAMILIES = frozenset({"opgg-augments", "opgg-build", "shard-data", "shard-mirror", "hero-catalog", "risk-provider", "other-upstream"})
_DATA_SOURCES = {"live": "live", "opgg": "live", "cache": "cache",
                 "snapshot": "fallback", "stale": "fallback"}
_IMAGE_CACHE = frozenset({"hit", "miss", "warming", "not-modified", "unknown"})
_ALLOWED_ERRORS = frozenset({
    "connect_timeout", "read_timeout", "timeout", "tls_error", "connection_error",
    "rate_limited", "upstream_4xx", "upstream_5xx", "invalid_response", "assessment_unavailable",
    "circuit_open", "parse_error", "unexpected_error", "validation_error",
    "cancelled", "access_rejected", "not_found", "unknown",
})
_current: ContextVar[Trace | None] = ContextVar("service_quality_trace", default=None)


def _enum(value, allowed, default="unknown"):
    return value if isinstance(value, str) and value in allowed else default


def _number(value, maximum=86400 * 365 * 1000):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return round(min(maximum, value), 3)


def _uuid4(value):
    # Only independently generated v4 IDs are retained. Arbitrary client IDs
    # may contain a QQ number or message ID; they are never written to storage.
    if not isinstance(value, str) or len(value) not in (32, 36):
        return ""
    try:
        parsed = uuid.UUID(value)
        return parsed.hex if parsed.version == 4 and parsed.variant == uuid.RFC_4122 else ""
    except (ValueError, AttributeError):
        return ""


def _commit(value):
    return value if isinstance(value, str) and _BUILD_RE.fullmatch(value) else "unknown"


def _error(exc):
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    error_class = _enum(getattr(exc, "error_class", None), _ALLOWED_ERRORS)
    if error_class != "unknown":
        return error_class
    name = type(exc).__name__.lower()
    if "connecttimeout" in name:
        return "connect_timeout"
    if "readtimeout" in name:
        return "read_timeout"
    if "timeout" in name:
        return "timeout"
    if "ssl" in name or "certificate" in name:
        return "tls_error"
    if "connection" in name:
        return "connection_error"
    if "jsondecode" in name or "parse" in name:
        return "parse_error"
    status = getattr(exc, "status_code", None)
    if status == 429:
        return "rate_limited"
    if status in (401, 403):
        return "access_rejected"
    if status == 404:
        return "not_found"
    if isinstance(status, int) and 400 <= status < 500:
        return "validation_error"
    return "unexpected_error"


def _observe(fn):
    """Telemetry must never change a business result or exception."""
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            return None
    return wrapped


class Trace:
    def __init__(self, feature, build):
        self.started = time.perf_counter()
        self.lock = threading.Lock()
        self.closed = False
        self.event = {
            "schema_version": "service-quality-event.v1",
            "request_id": uuid.uuid4().hex,
            "client_request_id": "",
            "build": _commit(build),
            "feature": _enum(feature, FEATURES),
            "outcome": "unknown",
            "error_code": "unknown",
            "access_mode": "unknown",
            "origin": "unknown",
            "freshness": "unknown",
            "age_seconds": None,
            "image_cache": "unknown",
            "image_assets": "unknown",
            "delivery": "unknown",
            "delivery_fallback": False,
            "spans": [],
            "omitted_spans": 0,
        }

    def update(self, **values):
        with self.lock:
            if not self.closed:
                self.event.update(values)

    @_observe
    def add(self, stage, duration, outcome, error="unknown", slot="", attempts=0, started=None):
        if stage not in STAGES:
            return
        duration = _number(duration)
        if duration is None:
            return
        if not isinstance(slot, str) or (not _SLOT_RE.fullmatch(slot) and slot not in _SOURCE_FAMILIES):
            slot = ""
        with self.lock:
            if self.closed:
                return
            if len(self.event["spans"]) >= MAX_SPANS:
                self.event["omitted_spans"] += 1
                return
            self.event["spans"].append({
                "stage": stage, "ms": duration, "outcome": _enum(outcome, OUTCOMES),
                "error": _enum(error, _ALLOWED_ERRORS), "slot": slot,
                "attempts": min(100, attempts) if isinstance(attempts, int) and attempts >= 0 else 0,
                "start_offset_ms": round(max(0.0, (started - self.started) * 1000), 3) if started is not None else None,
            })

    def finish(self, status, sent, size, elapsed, error=None):
        with self.lock:
            self.closed = True
            event = self.event
            if not sent:
                event["outcome"] = "cancelled" if error == "cancelled" else "failed"
            elif status >= 500 or status in (401, 403, 408, 429):
                event["outcome"] = "failed"
            elif status >= 400:
                event["outcome"] = "invalid" if status in (400, 406, 422) else "unknown"
            if error is not None:
                event["error_code"] = _enum(error, _ALLOWED_ERRORS)
            elif status == 429:
                event["error_code"] = "rate_limited"
            elif status == 404:
                event["error_code"] = "not_found"
            elif status >= 500 and event["error_code"] == "unknown":
                event["error_code"] = "upstream_5xx"
            elif event["outcome"] == "invalid":
                event["error_code"] = "validation_error"
            event.update(timestamp=int(time.time()), http_status=status, response_bytes=size,
                         duration_ms=round(max(0.0, elapsed), 3), response_complete=sent)
            return event


@_observe
def bind_request(feature, server_id, client_id=""):
    trace = _current.get()
    if trace is not None:
        trace.update(feature=_enum(feature, FEATURES),
                     request_id=_uuid4(server_id) or trace.event["request_id"],
                     client_request_id=_uuid4(client_id))


@_observe
def mark_result(feature, payload):
    """Inspect only known semantic fields; never retain the original payload."""
    trace = _current.get()
    if trace is None or not isinstance(payload, Mapping):
        return
    feature = _enum(feature, FEATURES)
    raw_source = payload.get("source")
    mode = _DATA_SOURCES.get(raw_source, "unknown") if isinstance(raw_source, str) else "unknown"
    origin_value = payload.get("cache_origin") if mode == "cache" else raw_source
    stale = (payload.get("stale") is True or payload.get("is_stale") is True
             or mode == "fallback" or origin_value in ("snapshot", "stale"))
    origin = ("snapshot" if stale else "upstream" if origin_value in ("live", "opgg") else "unknown")
    age = _number(payload.get("snapshot_age_seconds"), 365 * 86400)
    if age is None:
        age = _number(payload.get("stale_age_seconds"), 365 * 86400)
    # Only an aware timestamp is safe to convert. Legacy naive timestamps
    # remain unknown instead of assuming the host's timezone.
    if mode == "cache":
        # Cached metadata may describe age at insertion, not age now.
        age = None
    stamp = payload.get("snapshot_updated_at") or payload.get("updated_at")
    if isinstance(stamp, str) and len(stamp) <= 40:
        try:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                age = max(0, min(365 * 86400, int((datetime.now(timezone.utc) - parsed).total_seconds())))
        except (ValueError, OverflowError):
            pass
    outcome = "unknown"
    if feature == "battle":
        if payload.get("view") == "help" and payload.get("source") == "local":
            outcome = "success"
        elif payload.get("view") == "time" and payload.get("raw_ok") is True:
            outcome = "success" if payload.get("last_game_time_ms") is not None else "empty"
        elif payload.get("raw_ok") is False:
            outcome = "failed"
        elif payload.get("raw_ok") is True and isinstance(payload.get("recent_matches"), list):
            if payload.get("recent_matches"):
                outcome = "degraded" if payload.get("errors") else "success"
            elif payload.get("history_available") is True:
                outcome = "degraded" if payload.get("errors") else "empty"
            elif payload.get("history_available") is False or payload.get("errors"):
                outcome = "degraded"
        elif isinstance(payload.get("history"), list):
            outcome = "degraded" if payload.get("errors") else ("success" if payload["history"] else "empty")
    elif feature == "lolban":
        data = payload.get("data")
        if isinstance(data, Mapping) and data.get("status") in ("正常", "封禁"):
            outcome = "degraded" if data.get("query_status") == "partial" else "success"
    elif feature in ("aram", "shard"):
        if isinstance(payload.get("hero"), Mapping) and isinstance(payload.get("rows"), list):
            outcome = "success" if payload["rows"] else "unknown"
    elif feature == "dynamic":
        if isinstance(payload.get("text"), str) and payload["text"].strip():
            outcome = "success"
    elif feature in ("scammer", "peer"):
        status = payload.get("status")
        if status == "reported":
            outcome = "success"
        elif status == "no_record":
            outcome = "empty"
        elif status == "provider_unavailable":
            outcome = "failed"
    timing = payload.get("timing")
    optional_degraded = (feature == "aram" and isinstance(timing, Mapping)
                         and timing.get("build_status") in ("snapshot", "unavailable"))
    if (stale or optional_degraded) and outcome in ("success", "empty"):
        outcome = "degraded"
    trace.update(feature=feature, outcome=outcome, access_mode=mode, origin=origin,
                 freshness="stale" if stale else "fresh" if mode == "live" else "unknown",
                 age_seconds=age)


@_observe
def mark_query_failure(exc):
    trace = _current.get()
    if trace is not None:
        trace.update(error_code=_error(exc))


@_observe
def mark_delivery(kind, fallback=False):
    trace = _current.get()
    if trace is not None:
        trace.update(delivery=_enum(kind, {"text", "image", "forward", "svg", "structured"}),
                     delivery_fallback=bool(fallback))
        if fallback and trace.event["outcome"] in ("success", "empty"):
            trace.update(outcome="degraded")



@_observe
def delivery_timing(data_ready, delivery_started, render_started=None, render_finished=None, rendered=None):
    """Optional historical delivery timing contract; offsets use the API clock."""
    trace = _current.get()
    if trace is None:
        return None
    now = time.perf_counter()
    def offset(value):
        return round(max(0.0, (value - trace.started) * 1000), 1)
    timing = {
        "schema_version": "query-delivery-timing.v1",
        "query_ms": offset(data_ready),
        "delivery_prepare_ms": round((now - delivery_started) * 1000, 1),
        "api_total_ms": offset(now),
        "api_stage_offsets_ms": {
            "t7_payload_prepare_started": offset(delivery_started),
            "t7_payload_ready": offset(now),
        },
    }
    if render_started is not None and render_finished is not None:
        timing["render_ms"] = round((render_finished - render_started) * 1000, 1)
        timing["api_stage_offsets_ms"].update(
            t3_render_started=offset(render_started), t4_render_finished=offset(render_finished))
    if rendered is not None:
        headers = rendered.headers
        image = {"cache": _enum(headers.get("X-Image-Cache"), _IMAGE_CACHE),
                 "assets": _enum(headers.get("X-Image-Assets"), {"complete", "warming"}),
                 "bytes": len(rendered.body)}
        with trace.lock:
            spans = list(trace.event["spans"])
        for name, key in (("asset_prepare", "asset_ms"), ("encode", "encode_ms")):
            values = [item for item in spans if item["stage"] == name]
            if values:
                image[key] = round(sum(item["ms"] for item in values), 1)
                if name == "asset_prepare" and render_started is not None:
                    starts = [item["start_offset_ms"] for item in values if item["start_offset_ms"] is not None]
                    ends = [item["start_offset_ms"] + item["ms"] for item in values if item["start_offset_ms"] is not None]
                    if starts and ends:
                        image["asset_lookup_started_offset_ms"] = round(max(0.0, min(starts) - offset(render_started)), 1)
                        image["asset_available_offset_ms"] = round(max(0.0, max(ends) - offset(render_started)), 1)
        timing["image"] = image
    return timing


@_observe
def _image_result(result):
    trace = _current.get()
    if trace is None:
        return
    headers = getattr(result, "headers", {})
    cache = _enum(headers.get("X-Image-Cache"), _IMAGE_CACHE)
    assets = _enum(headers.get("X-Image-Assets"), {"complete", "warming"})
    if cache != "unknown":
        trace.update(image_cache=cache)
    if assets != "unknown":
        trace.update(image_assets=assets)


@contextmanager
def span(stage, slot=""):
    trace = _current.get()
    if trace is None:
        yield
        return
    started = time.perf_counter()
    outcome, error = "completed", "unknown"
    try:
        yield
    except asyncio.CancelledError:
        outcome, error = "cancelled", "cancelled"
        raise
    except Exception as exc:
        outcome, error = "failed", _error(exc)
        raise
    finally:
        trace.add(stage, (time.perf_counter() - started) * 1000, outcome, error, slot, started=started)


def _source_family(source):
    if not isinstance(source, str):
        return ""
    for prefix, family in (("opgg-aram-augments-", "opgg-augments"),
                           ("opgg-aram-build-", "opgg-build"),
                           ("lol-shard-data-mirror-", "shard-mirror"),
                           ("risk_provider_", "risk-provider")):
        if source.startswith(prefix):
            return family
    return {"lol-shard-data": "shard-data", "lol-hero-list": "hero-catalog"}.get(source, "other-upstream")


def measured(stage, *, http=False, image=False):
    """Wrap sync/async stages without changing arguments, results or exceptions."""
    def decorate(fn):
        @_observe
        def finish(trace, started, result=None, exc=None):
            if trace is None:
                return
            outcome = "completed"
            error = "unknown"
            attempts = 0
            if exc is not None:
                error = _error(exc)
                outcome = "cancelled" if error == "cancelled" else "failed"
            elif http:
                status = getattr(result, "status_code", 0)
                attempts = getattr(result, "attempts", 1)
                if getattr(result, "shared", False):
                    outcome = "shared"
                elif getattr(result, "ok", False):
                    outcome = "success"
                else:
                    outcome = "failed"
                    err = getattr(result, "error", None)
                    error = _enum(getattr(err, "error_class", None), _ALLOWED_ERRORS)
                    if error == "unknown" and isinstance(status, int):
                        error = ("rate_limited" if status == 429 else
                                 "upstream_5xx" if status >= 500 else
                                 "upstream_4xx" if status >= 400 else "unknown")
            elif image:
                _image_result(result)
                status = getattr(result, "status_code", 0)
                if isinstance(status, int) and status >= 400:
                    outcome = "failed"
            slot = _source_family(getattr(result, "source_id", None)) if http else ""
            trace.add(stage, (time.perf_counter() - started) * 1000, outcome, error, slot, attempts=attempts, started=started)
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def async_wrapper(*args, **kwargs):
                trace = _current.get()
                if trace is None:
                    return await fn(*args, **kwargs)
                started = time.perf_counter()
                try:
                    result = await fn(*args, **kwargs)
                except (Exception, asyncio.CancelledError) as exc:
                    finish(trace, started, exc=exc)
                    raise
                finish(trace, started, result=result)
                return result
            return async_wrapper
        @functools.wraps(fn)
        def sync_wrapper(*args, **kwargs):
            trace = _current.get()
            if trace is None:
                return fn(*args, **kwargs)
            started = time.perf_counter()
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                finish(trace, started, exc=exc)
                raise
            finish(trace, started, result=result)
            return result
        return sync_wrapper
    return decorate


_so1_lock = threading.Lock()
_so1 = {"transport": "unknown", "configured_accounts": None, "capacity": None,
        "waiting": 0, "inflight": 0}


def configure_so1(transport, accounts, capacity):
    with _so1_lock:
        _so1.update(transport=_enum(transport, {"playwright", "pure"}),
                    configured_accounts=_number(accounts, 1000), capacity=_number(capacity, 32))


@asynccontextmanager
async def observed_slot(semaphore):
    started = time.perf_counter()
    trace = _current.get()
    acquired = False
    with _so1_lock:
        _so1["waiting"] += 1
    try:
        async with semaphore:
            acquired = True
            with _so1_lock:
                _so1["waiting"] -= 1
                _so1["inflight"] += 1
            if trace is not None:
                trace.add("queue", (time.perf_counter() - started) * 1000, "completed")
            try:
                yield
            finally:
                with _so1_lock:
                    _so1["inflight"] -= 1
    finally:
        if not acquired:
            with _so1_lock:
                _so1["waiting"] -= 1
            if trace is not None:
                trace.add("queue", (time.perf_counter() - started) * 1000, "cancelled", "cancelled")


@_observe
def provider_attempt(index, elapsed_ms, ok, exc=None):
    trace = _current.get()
    if trace is not None:
        trace.add("provider_attempt", elapsed_ms, "success" if ok else "failed",
                  _error(exc) if exc is not None else "unknown",
                  "provider-%d" % min(999, max(1, index)))


class QualityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        feature = ROUTES.get((scope.get("method"), scope.get("path"))) if scope["type"] == "http" else None
        owner = scope.get("app")
        state = getattr(owner, "state", None)
        writer = getattr(state, "quality_writer", None)
        if feature is None or writer is None:
            await self.app(scope, receive, send)
            return
        trace = Trace(feature, getattr(state, "build_info", {}).get("commit_sha"))
        token = _current.set(trace)
        status, size, sent, error = 0, 0, False, None
        finished_at = None

        async def observed_send(message):
            nonlocal status, size, sent, finished_at
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
            if message["type"] == "http.response.body":
                size += len(message.get("body", b""))
                if not message.get("more_body", False):
                    sent = True
                    finished_at = time.perf_counter()

        try:
            await self.app(scope, receive, observed_send)
        except (Exception, asyncio.CancelledError) as exc:
            error = _error(exc)
            raise
        finally:
            _current.reset(token)
            try:
                event = trace.finish(status, sent, size,
                                     ((finished_at or time.perf_counter()) - trace.started) * 1000, error)
                writer.submit(event)
            except Exception:
                # Never mask the original response or exception.
                LOG.warning("quality event collection failed")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS quality_events (
    request_id TEXT PRIMARY KEY, ts INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quality_events_ts ON quality_events(ts);
CREATE TABLE IF NOT EXISTS quality_buckets (
    resolution INTEGER NOT NULL, bucket INTEGER NOT NULL, build TEXT NOT NULL,
    feature TEXT NOT NULL, metric TEXT NOT NULL, label TEXT NOT NULL,
    outcome TEXT NOT NULL, bin INTEGER NOT NULL, n INTEGER NOT NULL,
    total REAL NOT NULL, maximum REAL NOT NULL,
    PRIMARY KEY (resolution,bucket,build,feature,metric,label,outcome,bin)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS quality_status (
    role TEXT PRIMARY KEY, ts INTEGER NOT NULL, body TEXT NOT NULL
);
"""
_UPSERT = """
INSERT INTO quality_buckets VALUES(?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(resolution,bucket,build,feature,metric,label,outcome,bin)
DO UPDATE SET n=n+excluded.n, total=total+excluded.total, maximum=max(maximum,excluded.maximum)
"""


def _samples(event):
    outcome = event["outcome"]
    yield "request", "", outcome, event["duration_ms"]
    yield "source", event["access_mode"], outcome, 0
    yield "origin", event["origin"], outcome, 0
    yield "freshness", event["freshness"], outcome, 0
    yield "http", str(event["http_status"]), outcome, 0
    yield "error", event["error_code"], outcome, 0
    yield "delivery", event["delivery"], "degraded" if event["delivery_fallback"] else outcome, 0
    if event["age_seconds"] is not None:
        yield "data_age", "", outcome, event["age_seconds"]
    if event["image_cache"] != "unknown":
        yield "image_cache", event["image_cache"], outcome, 0
    if event["image_assets"] != "unknown":
        yield "image_assets", event["image_assets"], outcome, 0
    yield "response_bytes", "", outcome, event["response_bytes"]
    if event["omitted_spans"]:
        yield "omitted_spans", "", "failed", event["omitted_spans"]
    for stage in event["spans"]:
        label = stage["stage"] + (":" + stage["slot"] if stage["slot"] else "")
        yield "stage", label, stage["outcome"], stage["ms"]
        if stage["outcome"] == "failed":
            yield "stage_error", label + ":" + stage["error"], "failed", 0
        if stage["attempts"]:
            yield "attempts", label, stage["outcome"], stage["attempts"]


def _aggregate(acc, ts, build, feature, metric, label, outcome, value):
    for resolution, _ in RESOLUTIONS:
        key = (resolution, ts // resolution * resolution, build, feature,
               metric, label, outcome, bisect.bisect_left(LIMITS, value))
        item = acc.setdefault(key, [0, 0.0, 0.0])
        item[0] += 1
        item[1] += value
        item[2] = max(item[2], value)


def _process_memory():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Memory(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage", "PrivateUsage",
                )
            ]
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        info = Memory()
        info.cb = ctypes.sizeof(info)
        get_memory = ctypes.windll.psapi.GetProcessMemoryInfo
        get_memory.argtypes = (wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD)
        get_memory.restype = wintypes.BOOL
        if get_memory(kernel.GetCurrentProcess(), ctypes.byref(info), info.cb):
            return int(info.WorkingSetSize), int(info.PrivateUsage)
    elif Path("/proc/self/statm").exists():
        pages = Path("/proc/self/statm").read_text().split()
        return int(pages[1]) * os.sysconf("SC_PAGE_SIZE"), None
    return None, None


class QualityWriter:
    """One daemon per process. SQLite is owned by the writer, never request handlers."""
    def __init__(self, path=None, *, role="api", build="unknown", capacity=MAX_QUEUE):
        self.path = Path(DB_PATH if path is None else path)
        self.role = _enum(role, {"api", "control"}, "api")
        self.build = _commit(build)
        self.events = queue.Queue(maxsize=capacity)
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.accepted = self.written = self.dropped = 0
        self.started_at = int(time.time())
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="service-quality-" + self.role, daemon=True)
            self.thread.start()

    def submit(self, event):
        with self.lock:
            if self.stop_event.is_set():
                self.dropped += 1
                return
            try:
                self.events.put_nowait(event)
                self.accepted += 1
            except queue.Full:
                self.dropped += 1

    def stop(self):
        with self.lock:
            self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=3)

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=0.5)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA max_page_count=65536")
            db.execute("PRAGMA journal_size_limit=16777216")
            db.execute("PRAGMA wal_autocheckpoint=1000")
            db.executescript(_SCHEMA)
            db.commit()
            return db
        except Exception:
            db.close()
            raise

    def _status(self, db, now, cpu_percent=None, rss=None, private=None):
        with self.lock:
            state = {"build": self.build, "pid": os.getpid(), "started_at": self.started_at,
                     "accepted": self.accepted, "written": self.written, "dropped": self.dropped,
                     "pending": self.events.qsize(), "stopping": self.stop_event.is_set(),
                     "cpu_percent": cpu_percent, "rss_bytes": rss, "private_bytes": private}
        if self.role == "api":
            with _so1_lock:
                state["so1"] = dict(_so1)
        db.execute("INSERT OR REPLACE INTO quality_status VALUES(?,?,?)",
                   (self.role, now, json.dumps(state, separators=(",", ":"))))

    def _batch(self, db, events):
        acc = {}
        inserted = 0
        with db:
            for event in events:
                detail = json.dumps(event, ensure_ascii=True, separators=(",", ":"))
                if len(detail) > MAX_DETAIL_BYTES:
                    raise ValueError("quality event too large")
                cursor = db.execute("INSERT OR IGNORE INTO quality_events VALUES(?,?,?)",
                                    (event["request_id"], event["timestamp"], detail))
                if not cursor.rowcount:
                    continue
                inserted += 1
                for metric, label, outcome, value in _samples(event):
                    _aggregate(acc, event["timestamp"], event["build"], event["feature"],
                               metric, label, outcome, value)
            db.executemany(_UPSERT, [(*key, *values) for key, values in acc.items()])
        return inserted

    def _prune(self, db, now):
        backlog = False
        with db:
            cursor = db.execute("DELETE FROM quality_events WHERE request_id IN "
                                "(SELECT request_id FROM quality_events WHERE ts<? LIMIT 1000)",
                                (now - 7 * 86400,))
            backlog = cursor.rowcount >= 1000
            for resolution, days in RESOLUTIONS:
                key = "(resolution,bucket,build,feature,metric,label,outcome,bin)"
                cursor = db.execute(
                    f"DELETE FROM quality_buckets WHERE {key} IN "
                    f"(SELECT {key[1:-1]} FROM quality_buckets WHERE resolution=? AND bucket<? LIMIT 2000)",
                    (resolution, now - days * 86400))
                backlog = backlog or cursor.rowcount >= 2000
        return backlog

    def _wal_ready(self, db):
        wal = Path(str(self.path) + "-wal")
        if wal.exists() and wal.stat().st_size >= 64 * MIB:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return not wal.exists() or wal.stat().st_size < 64 * MIB

    def _run(self):
        db = None
        next_status = next_prune = next_error_log = 0.0
        previous_wall, previous_cpu = time.monotonic(), time.process_time()
        try:
            while not self.stop_event.is_set() or not self.events.empty():
                batch = []
                try:
                    batch.append(self.events.get(timeout=0.25))
                    while len(batch) < 128:
                        batch.append(self.events.get_nowait())
                except queue.Empty:
                    pass
                try:
                    volume = disk_state(self.path)
                    if volume["state"] in {"critical", "unknown"}:
                        raise OSError("quality disk unavailable")
                    if db is None:
                        if volume["state"] != "ok" and not self.path.is_file():
                            raise OSError("quality disk pressure")
                        db = self._connect()
                    now = time.monotonic()
                    if not self._wal_ready(db):
                        raise OSError("quality WAL pressure")
                    # Retention must run before writes, including after SQLITE_FULL.
                    if now >= next_prune and self.role == "api":
                        next_prune = now + 60
                        backlog = self._prune(db, int(time.time()))
                        next_prune = now + (60 if backlog else 3600)
                    if not self._wal_ready(db):
                        raise OSError("quality WAL pressure after maintenance")
                    if volume["state"] != "ok":
                        raise OSError("quality disk pressure")
                    if batch:
                        inserted = self._batch(db, batch)
                        with self.lock:
                            self.written += inserted
                            self.dropped += len(batch) - inserted
                        batch = []
                    now = time.monotonic()
                    if now >= next_status:
                        cpu = time.process_time()
                        cpu_percent = round(100 * max(0, cpu - previous_cpu) / max(0.001, now - previous_wall), 2)
                        previous_wall, previous_cpu = now, cpu
                        try:
                            rss, private = _process_memory()
                        except Exception:
                            rss, private = None, None
                        ts = int(time.time())
                        acc = {}
                        for label, value in (("cpu_percent", cpu_percent), ("rss_bytes", rss), ("private_bytes", private)):
                            if value is not None:
                                _aggregate(acc, ts, self.build, self.role, "resource", label, "completed", value)
                        with db:
                            db.executemany(_UPSERT, [(*key, *values) for key, values in acc.items()])
                            self._status(db, ts, cpu_percent, rss, private)
                        next_status = now + 30
                except Exception as exc:
                    if isinstance(exc, sqlite3.OperationalError) and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                        next_prune = min(next_prune, time.monotonic() + 60)
                    with self.lock:
                        self.dropped += len(batch)
                    if db is not None:
                        db.close()
                        db = None
                    if time.monotonic() >= next_error_log:
                        LOG.warning("quality writer unavailable: %s", type(exc).__name__)
                        next_error_log = time.monotonic() + 60
                    if self.stop_event.wait(1):
                        break
            with self.lock:
                while not self.events.empty():
                    try:
                        self.events.get_nowait()
                        self.dropped += 1
                    except queue.Empty:
                        break
            if db is not None and disk_state(self.path)["state"] == "ok" and self._wal_ready(db):
                with db:
                    self._status(db, int(time.time()))
        except Exception as exc:
            LOG.warning("quality writer stopped: %s", type(exc).__name__)
        finally:
            if db is not None:
                db.close()


def _read_only(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)


def _stat(rows):
    bins = Counter()
    outcomes = Counter()
    count = 0
    total = maximum = 0.0
    for outcome, bin_id, n, value, peak in rows:
        bins[bin_id] += n
        outcomes[outcome] += n
        count += n
        total += value
        maximum = max(maximum, peak)
    def percentile(p, minimum):
        if count < minimum:
            return None
        target = math.ceil(p * count)
        running = 0
        for i, n in sorted(bins.items()):
            running += n
            if running >= target:
                return LIMITS[i] if i < len(LIMITS) else None
        return None
    success = outcomes["success"] + outcomes["empty"] + outcomes["degraded"]
    denominator = success + outcomes["failed"] + outcomes["unknown"] + outcomes["cancelled"]
    return {"n": count, "outcomes": dict(outcomes), "success_rate": round(100 * success / denominator, 2)
            if denominator else None, "mean": round(total / count, 2) if count else None,
            "max": round(maximum, 2) if count else None,
            "p50": percentile(.5, 1), "p95": percentile(.95, 20),
            "p99": percentile(.99, 100), "overflow": bins[len(LIMITS)]}


def read_summary(window="24h", feature="all", build="all", path=None, now=None):
    path = DB_PATH if path is None else path
    if window not in WINDOWS or feature not in FEATURES | {"all"}:
        raise ValueError("invalid quality filter")
    if build != "all" and build != "unknown" and _commit(build) == "unknown":
        raise ValueError("invalid quality build")
    now = int(time.time()) if now is None else int(now)
    seconds, resolution = WINDOWS[window]
    since = (now - seconds) // resolution * resolution
    result = {"schema_version": "service-quality-summary.v1", "state": "unavailable",
              "from": since, "to": now, "resolution_seconds": resolution,
              "requests": _stat([]), "metrics": [], "features": [], "builds": [],
              "trend": [], "runtime": {}, "findings": [], "recent": [], "rates": {}}
    try:
        with closing(_read_only(path)) as db:
            db.execute("BEGIN")
            args = [resolution, since, now]
            where = "resolution=? AND bucket>=? AND bucket<=?"
            if feature != "all":
                where += " AND feature=?"
                args.append(feature)
            if build != "all":
                where += " AND build=?"
                args.append(build)
            rows = db.execute(
                "SELECT feature,metric,label,outcome,bin,sum(n),sum(total),max(maximum) "
                "FROM quality_buckets WHERE " + where +
                " GROUP BY feature,metric,label,outcome,bin", args).fetchall()
            groups = defaultdict(list)
            per_feature = defaultdict(list)
            request_rows = []
            for feat, metric, label, outcome, bin_id, n, total, peak in rows:
                sample = (outcome, bin_id, n, total, peak)
                groups[(metric, label)].append(sample)
                if metric == "request":
                    per_feature[feat].append(sample)
                    request_rows.append(sample)
            result["requests"] = _stat(request_rows)
            result["features"] = [{"feature": feat, **_stat(items)} for feat, items in sorted(per_feature.items())]
            result["metrics"] = [{"metric": m, "label": label, **_stat(items), "success_rate": None}
                                 for (m, label), items in sorted(groups.items()) if m != "request"]
            for metric, positive, eligible in (
                ("source", {"cache"}, {"cache", "live", "fallback"}),
                ("origin", {"snapshot"}, {"snapshot", "upstream"}),
                ("image_cache", {"hit", "not-modified"}, {"hit", "not-modified", "miss", "warming"}),
            ):
                counts = {x["label"]: x["n"] for x in result["metrics"] if x["metric"] == metric}
                total = sum(counts.get(key, 0) for key in eligible)
                numerator = sum(counts.get(key, 0) for key in positive)
                result["rates"][metric] = {"numerator": numerator, "denominator": total,
                                            "rate": round(numerator / total * 100, 2) if total else None}
            for sha, *data in db.execute(
                "SELECT build,outcome,bin,sum(n),sum(total),max(maximum) FROM quality_buckets WHERE " +
                where + " AND metric='request' GROUP BY build,outcome,bin", args):
                groups[("build", sha)].append(tuple(data))
            result["builds"] = [{"build": sha, **_stat(items)} for (m, sha), items in sorted(groups.items()) if m == "build"]
            trend = defaultdict(list)
            for bucket, *data in db.execute(
                "SELECT bucket,outcome,bin,sum(n),sum(total),max(maximum) FROM quality_buckets WHERE " +
                where + " AND metric='request' GROUP BY bucket,outcome,bin", args):
                trend[bucket].append(tuple(data))
            result["trend"] = [{"bucket": b, **_stat(items)} for b, items in sorted(trend.items())]
            for role, ts, body in db.execute("SELECT role,ts,body FROM quality_status"):
                if role in ("api", "control"):
                    value = json.loads(body)
                    value["heartbeat_at"] = ts
                    value["stale"] = now - ts > 90 or bool(value.get("stopping"))
                    result["runtime"][role] = value
            for (body,) in db.execute("SELECT body FROM quality_events WHERE ts>=? ORDER BY ts DESC LIMIT 1000", (since,)):
                event = json.loads(body)
                if feature != "all" and event.get("feature") != feature:
                    continue
                if build != "all" and event.get("build") != build:
                    continue
                result["recent"].append({key: event.get(key) for key in
                    ("request_id", "timestamp", "feature", "build", "outcome",
                     "http_status", "duration_ms", "error_code")})
                if len(result["recent"]) >= 30:
                    break
            api = result["runtime"].get("api", {})
            result["state"] = "stale" if api.get("stale", True) else "ok"
            if api.get("dropped", 0):
                result["state"] = "incomplete"
            for feat in result["features"]:
                n = feat["n"]
                if n >= 20 and feat["outcomes"].get("failed", 0) / n >= .2:
                    result["findings"].append({"code": "high_failure_fraction", "feature": feat["feature"],
                                               "n": n, "failed": feat["outcomes"]["failed"],
                                               "next": "inspect_failed_traces"})
            for metric in result["metrics"]:
                if metric["metric"] == "stage" and metric["n"] >= 20 and metric["p95"] is not None:
                    if metric["p95"] >= 5000:
                        result["findings"].append({"code": "slow_stage", "stage": metric["label"],
                                                   "n": metric["n"], "p95_ms": metric["p95"],
                                                   "next": "compare_stage_against_release_baseline"})
            if api.get("dropped", 0):
                result["findings"].append({"code": "collection_incomplete",
                                           "dropped": api["dropped"],
                                           "next": "inspect_writer_and_disk"})
            if api.get("stale", True):
                result["findings"].append({"code": "collector_heartbeat_missing_or_stale",
                                           "next": "inspect_local_api_process"})
    except (sqlite3.Error, OSError, ValueError):
        # Missing/unavailable DB is not a successful query window.
        result["state"] = "unavailable"
    return result


def read_trace(request_id, path=None):
    path = DB_PATH if path is None else path
    identity = _uuid4(request_id)
    if not identity:
        return None
    try:
        with closing(_read_only(path)) as db:
            row = db.execute("SELECT body FROM quality_events WHERE request_id=?", (identity,)).fetchone()
            return json.loads(row[0]) if row else None
    except (sqlite3.Error, OSError, ValueError):
        return None
