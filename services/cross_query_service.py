import asyncio
import hashlib
import logging
import time
import unicodedata
from copy import deepcopy
from cache import TTLCache
from typing import Any, Dict, List, Optional

from core.context import AppContext
from services.service_quality import measured, span
from services.cross_formatter import (
    BattleAccessError, BattleIdentityError, MatchRiotIds, build_cross_pretty, validate_battle_identity,
)
from services.cross_snapshot_service import get_cross_snapshot, upsert_cross_snapshot
from services.lol_static import (
    REGION_CODE_NAMES, format_last_game_activity, get_static_lol_data,
    last_game_timestamp_ms, resolve_region_display,
)
from services.wegame_gateway_client import WEGAME_PROVIDER_FIELD, WEGAME_PROVIDER_VALUE
from so1_client import So1ClientError
from services.storage_governance import SNAPSHOT_MAX_AGE_DAYS

logger = logging.getLogger("LOLDataSystem")


@measured("parse")
def consume_cross_raw(raw_payload: Dict[str, Any]) -> Dict[str, Any]:
    basic = None
    rank = None
    history = None
    errors: List[Dict[str, Any]] = []
    for url, payload in raw_payload.items():
        data_obj = payload.get("data") if isinstance(payload, dict) else payload
        success = payload.get("success") is True if isinstance(payload, dict) else False
        if not success:
            err = payload.get("error") if isinstance(payload, dict) else None
            errors.append(
                {
                    "endpoint": url,
                    "code": (err or {}).get("errCode") if isinstance(err, dict) else None,
                    "message": (err or {}).get("message") if isinstance(err, dict) else "查询失败",
                    "trace": (err or {}).get("trace") if isinstance(err, dict) else None,
                    "request": payload.get("_request") if isinstance(payload, dict) else None,
                }
            )
        if "/customize-summoner-basic-by-name-region" in url and success:
            basic = data_obj
        elif "/origin-summoner-ranked-stats" in url and success:
            rank = data_obj
        elif "/customize-normal-match-history-simplified" in url and success:
            history = data_obj
    recoverable = any(
        "/customize-normal-match-history-simplified" in url
        and isinstance(payload, dict) and payload.get("success") is False
        and payload.get("recoverable_history_failure") is True
        for url, payload in raw_payload.items()
    )
    return {"basic": basic, "rank": rank, "history": history, "errors": errors,
            "recoverable_history_failure": recoverable}


class BattleBusyError(RuntimeError):
    status_code = 429
    detail = "战绩查询繁忙，请稍后再试"

    def __init__(self) -> None:
        super().__init__(self.detail)


class _BattleState:
    def __init__(self, cache_seconds: int) -> None:
        self.data = TTLCache(ttl_seconds=max(0, min(cache_seconds, 60)), max_size=128)
        self.activity = TTLCache(ttl_seconds=max(0, min(cache_seconds, 30)), max_size=128)
        self.revoked = TTLCache(ttl_seconds=120, max_size=512)
        self.inflight: Dict[str, asyncio.Task] = {}
        self.invalidated: set[asyncio.Task] = set()
        self.writes: set[asyncio.Task] = set()
        self.static_refresh: Optional[asyncio.Task] = None
        self.static_refresh_after = 0.0


def _state(ctx: AppContext) -> _BattleState:
    state = getattr(ctx, "_battle_state", None)
    if state is None:
        state = _BattleState(int(ctx.config.cache_seconds))
        ctx._battle_state = state
    return state


def _canonical_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _canonical_region(region: Optional[str]) -> str:
    value = str(region or "").strip()
    for code, name in REGION_CODE_NAMES.items():
        if value.casefold() == code.casefold() or value == name:
            return code
    return value


def _validate_request_name(name: str) -> None:
    if (name.count("#") != 1 or len(name) > 128
            or not all(part.strip() for part in name.split("#", 1))):
        raise BattleIdentityError()


def _cache_key(name: str, region: str) -> str:
    return _canonical_name(name) + "|" + (region or "AUTO")


def _mark_revoked(state: _BattleState, name: str) -> None:
    canonical = _canonical_name(name)
    state.revoked.set(canonical, time.monotonic())
    prefix = canonical + "|"
    state.data.discard_prefix(prefix)
    state.activity.discard_prefix(prefix)
    # Denial must also invalidate overlapping flights, even if a bounded
    # revocation cache later evicts its marker under load.
    for key, task in state.inflight.items():
        if key.partition(":")[2].startswith(prefix):
            state.invalidated.add(task)


def _check_fresh_authorization(state: _BattleState, name: str, started: float) -> None:
    revoked = state.revoked.get(_canonical_name(name))
    if asyncio.current_task() in state.invalidated or (type(revoked) in (int, float) and revoked >= started):
        raise BattleAccessError()


def _cached(state: _BattleState, cache: TTLCache, key: str, name: str) -> Optional[Dict[str, Any]]:
    entry, ttl = cache.get_with_remaining_ttl(key)
    if not isinstance(entry, tuple) or len(entry) != 2:
        return None
    started, payload = entry
    if not isinstance(payload, dict) or not payload.get("identity_verified"):
        return None
    try:
        _check_fresh_authorization(state, name, started)
    except BattleAccessError:
        return None
    return {**payload, "source": "cache", "cache_origin": "live", "cache_expires_in": ttl}


async def _singleflight(state: _BattleState, key: str, factory) -> Dict[str, Any]:
    task = state.inflight.get(key)
    if task is None:
        if len(state.inflight) >= 64:
            raise BattleBusyError()
        task = asyncio.create_task(factory())
        state.inflight[key] = task

        def finished(done):
            if state.inflight.get(key) is done:
                state.inflight.pop(key, None)
            state.invalidated.discard(done)
            if not done.cancelled():
                done.exception()  # Consume a failure even if all waiters cancelled.

        task.add_done_callback(finished)
    return dict(await asyncio.shield(task))


def _identity_binding(basic: Dict[str, Any]) -> str:
    # Internal binding only, never used as a public identifier or metric label.
    return hashlib.sha256(
        (basic["_resolved_server_id"] + "\0" + basic["puuid"]).encode("utf-8")
    ).hexdigest()


def _queue_snapshot(ctx: AppContext, state: _BattleState, *, name: str,
                    region: str, payload: Dict[str, Any], binding: str) -> None:
    if len(state.writes) >= 8:
        logger.warning("battle snapshot admission busy")
        return

    async def save():
        try:
            db = await asyncio.to_thread(ctx.ensure_db)
            if db is not None:
                await upsert_cross_snapshot(
                    db, query_name=name, region=region or "AUTO", display_name=name,
                    payload_pretty={**payload, "snapshot_identity_binding": binding},
                    payload_raw=None,
                )
        except Exception:
            logger.warning("battle snapshot write unavailable")

    task = asyncio.create_task(save())
    state.writes.add(task)
    task.add_done_callback(state.writes.discard)


def _schedule_static_refresh(ctx: AppContext, state: _BattleState) -> None:
    # The only network work here is optional game-name metadata, never
    # another player query. At most one bounded background refresh per app.
    if not isinstance(ctx, AppContext) or isinstance(ctx.cross_cache.get("lol_static_zh_cn"), dict):
        return
    if state.static_refresh is not None and not state.static_refresh.done():
        return
    now = time.monotonic()
    if now < state.static_refresh_after:
        return
    state.static_refresh_after = now + 60

    async def refresh():
        try:
            await asyncio.to_thread(get_static_lol_data, cache=ctx.cross_cache, logger=ctx.logger)
        except Exception:
            logger.warning("battle static metadata refresh unavailable")

    state.static_refresh = asyncio.create_task(refresh())


def _activity_payload(name: str, region: str, basic: Dict[str, Any]) -> Dict[str, Any]:
    stamp = last_game_timestamp_ms(basic)
    return {
        "name": name, "region": resolve_region_display(region or basic["_resolved_server_id"], basic, []),
        "last_online_time": format_last_game_activity(stamp),
        "last_game_time_ms": stamp, "data_updated_at_ms": int(time.time() * 1000),
        "source": "live", "is_stale": False, "history_available": False,
        "identity_verified": True, "raw_ok": True, "cache_expires_in": 30,
    }


@measured("query_data")
async def query_cross_time(ctx: AppContext, *, name: str, region: Optional[str]) -> Dict[str, Any]:
    _validate_request_name(name)
    region_str = _canonical_region(region)
    state = _state(ctx)
    key = _cache_key(name, region_str)
    for cache in (state.data, state.activity):
        cached = _cached(state, cache, key, name)
        if cached is not None:
            return {**{k: cached.get(k) for k in (
                "name", "region", "last_online_time", "last_game_time_ms",
                "data_updated_at_ms", "source", "cache_origin", "is_stale",
                "identity_verified", "raw_ok", "cache_expires_in")}, "history_available": False}
    async def fetch():
        started = time.monotonic()
        profile_query = getattr(ctx.so1_client, "query_profile", None)
        try:
            if callable(profile_query):
                basic = await profile_query(name, region_name=region_str or None)
            else:
                raw = await ctx.so1_client.query_summoner(name, region_name=region_str or None)
                basic = consume_cross_raw(raw)["basic"]
            basic = validate_battle_identity(name, region_str, basic)
            _check_fresh_authorization(state, name, started)
        except (BattleAccessError, BattleIdentityError, So1ClientError):
            _mark_revoked(state, name)
            raise
        result = _activity_payload(name, region_str, basic)
        result["cache_expires_in"] = state.activity.ttl_seconds
        state.activity.set(key, (started, result))
        return result
    return await _singleflight(state, "time:" + key, fetch)


async def _recover_history(ctx: AppContext, name: str, region: str, basic: Dict[str, Any],
                           rank: Any, pretty: Dict[str, Any]) -> Dict[str, Any]:
    """A live overview is not a new successful history response.

    Keep the previously admitted PUBLIC-only historical reuse boundary.
    Unverified metadata must not revive previously collected history.
    """
    db = getattr(ctx, "db", None) if basic.get("privacy") == "PUBLIC" else None
    row = await get_cross_snapshot(db, query_name=name, region=region or "AUTO") if db else None
    cached = row.get("payload_pretty") if isinstance(row, dict) and row.get("is_success") else None
    observed = cached.get("data_updated_at_ms") if isinstance(cached, dict) else None
    age_ms = int(time.time() * 1000) - observed if type(observed) is int else -1
    if (0 <= age_ms <= SNAPSHOT_MAX_AGE_DAYS * 86400 * 1000
            and isinstance(cached, dict) and cached.get("identity_verified") is True
            and cached.get("snapshot_identity_binding") == _identity_binding(basic)
            and isinstance(cached.get("battle_v2"), dict)
            and cached["battle_v2"].get("version") == 2):
        current_ranked = pretty["battle_v2"]["ranked"]
        model = {**cached["battle_v2"], "ranked": current_ranked}
        return {
            **pretty, "battle_v2": model,
            "recent_matches": cached.get("recent_matches", []),
            "winrate_recent": cached.get("winrate_recent", "未知"),
            "avg_kda_recent": cached.get("avg_kda_recent"),
            "source": "snapshot", "is_stale": True, "history_available": True,
            "snapshot_updated_at": format_last_game_activity(observed) + "+08:00",
            "errors": [{"message": "近期详细战绩来自历史快照"}], "cache_expires_in": 0,
        }
    return {**pretty, "source": "live", "history_available": False,
            "winrate_recent": "未知", "avg_kda_recent": None,
            "errors": [{"message": "近期详细战绩暂不可用"}], "cache_expires_in": 0}


@measured("query_data")
async def query_cross(ctx: AppContext, *, name: str, region: Optional[str], output_format: str,
                      image_match_key: tuple[str, str] | None = None) -> Dict[str, Any]:
    _validate_request_name(name)
    region_str = _canonical_region(region)
    state = _state(ctx)
    key = _cache_key(name, region_str)
    cached = _cached(state, state.data, key, name) if output_format != "raw" else None

    async def fetch():
        started = time.monotonic()
        try:
            raw = await ctx.so1_client.query_summoner(name, region_name=region_str or None)
            parsed = consume_cross_raw(raw)
            basic = validate_battle_identity(name, region_str, parsed["basic"])
            rank, history = parsed["rank"], parsed["history"]
            partial = parsed["recoverable_history_failure"] and history is None
            if history is None and not partial:
                # A failed history response is not an empty successful result.
                raise So1ClientError("so1 match history lookup failed")
            if partial and output_format == "raw":
                raise RuntimeError("原始战绩暂不可用")
            match_riot_ids: MatchRiotIds = {}
            with span("parse"):
                pretty = build_cross_pretty(
                    name=name, region=region_str, basic=basic, rank=rank,
                    history=[] if partial else history, errors=[],
                    cache=ctx.cross_cache, logger=ctx.logger, match_riot_ids=match_riot_ids,
                )
            _check_fresh_authorization(state, name, started)
            pretty.update(source="live", is_stale=False, snapshot_updated_at="",
                          data_updated_at_ms=int(time.time() * 1000), identity_verified=True,
                          cache_expires_in=state.data.ttl_seconds)
            if partial:
                result = await _recover_history(ctx, name, region_str, basic, rank, pretty)
                _check_fresh_authorization(state, name, started)
                return result
            # The existing TTL and revocation policy apply to labels and
            # stats together. Snapshot writes only receive the shared model.
            live_payload = {**pretty, "_match_riot_ids": match_riot_ids}
            if output_format == "raw":
                public_history = deepcopy(history)
                safe_fields = {"championID", "championId", "championName", "teamId",
                               "kills", "deaths", "assists", "win", "goldEarned",
                               "totalDamageDealtToChampions", "totalDamageTaken"}
                for game in public_history:
                    game["participants"] = [
                        p if p.get("puuid") == basic["puuid"] else {
                            k: v for k, v in p.items() if k in safe_fields
                        } for p in game["participants"] if isinstance(p, dict)
                    ]
                response = {
                    "name": name, "region": region_str, "basic": {
                        k: v for k, v in basic.items() if not k.startswith("_resolved_")
                    }, "ranked": rank, "history": public_history,
                    "raw_endpoint_count": len(raw), "errors": [],
                    "source": "live", "is_stale": False, "snapshot_updated_at": "",
                    "cache_expires_in": 0,
                }
            else:
                response = live_payload
            state.data.set(key, (started, live_payload))
            _schedule_static_refresh(ctx, state)
            # Preserve existing persistent retention eligibility; a fresh
            # successful response need not be retained as historical data.
            # WeGame fallback results use WeGame's openid as puuid and a
            # different history window, so they stay out of the So1 snapshot
            # namespace and can never overwrite or masquerade as So1 history.
            if (
                basic.get("privacy") == "PUBLIC"
                and basic.get(WEGAME_PROVIDER_FIELD) != WEGAME_PROVIDER_VALUE
            ):
                _queue_snapshot(ctx, state, name=name, region=region_str, payload=pretty,
                                binding=_identity_binding(basic))
            return response
        except (BattleAccessError, BattleIdentityError):
            _mark_revoked(state, name)
            raise
        except So1ClientError:
            _mark_revoked(state, name)
            logger.warning("battle upstream rejected")
            raise RuntimeError("战绩查询暂不可用") from None

    result = cached if cached is not None else await _singleflight(
        state, ("raw:" if output_format == "raw" else "full:") + key, fetch,
    )
    match_riot_ids = result.pop("_match_riot_ids", {})
    if image_match_key is not None and image_match_key in match_riot_ids:
        result["view_match_riot_ids"] = match_riot_ids[image_match_key]
    return result
