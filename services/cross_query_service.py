import logging
import time
from copy import deepcopy
from typing import Any, Dict, List, Optional

from core.context import AppContext
from services.service_quality import measured, span
from services.cross_formatter import (
    BattleAccessError, BattleIdentityError, build_cross_pretty, validate_public_profile,
)
from services.cross_snapshot_service import upsert_cross_snapshot
from services.lol_static import format_last_game_activity, last_game_timestamp_ms, resolve_region_display
from so1_client import So1ClientError

logger = logging.getLogger("LOLDataSystem")


@measured("parse")
def consume_cross_raw(raw_payload: Dict[str, Any]) -> Dict[str, Any]:
    basic = None
    rank = None
    history = None
    errors: List[Dict[str, Any]] = []
    for url, payload in raw_payload.items():
        data_obj = payload.get("data") if isinstance(payload, dict) else payload
        success = bool(payload.get("success")) if isinstance(payload, dict) else data_obj is not None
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
    return {"basic": basic, "rank": rank, "history": history, "errors": errors}


def _validate_request_name(name: str) -> None:
    if name.count("#") != 1 or not all(part.strip() for part in name.split("#", 1)):
        raise BattleIdentityError()


@measured("query_data")
async def query_cross_time(ctx: AppContext, *, name: str, region: Optional[str]) -> Dict[str, Any]:
    """Only return an activity timestamp from a currently verified public profile."""
    _validate_request_name(name)
    region_str = region.strip() if region else ""
    profile_query = getattr(ctx.so1_client, "query_profile", None)
    try:
        if callable(profile_query):
            basic = await profile_query(name, region_name=region_str or None)
        else:
            raw = await ctx.so1_client.query_summoner(name, region_name=region_str or None)
            basic = consume_cross_raw(raw)["basic"]
        basic = validate_public_profile(name, region_str, basic)
    except (BattleAccessError, BattleIdentityError, So1ClientError):
        ctx.cross_cache.set(f"cross:verified-v2:{name}:{region_str or 'AUTO'}", None)
        raise
    stamp = last_game_timestamp_ms(basic)
    return {
        "name": name,
        "region": resolve_region_display(region_str or basic["_resolved_server_id"], basic, []),
        "last_online_time": format_last_game_activity(stamp),
        "last_game_time_ms": stamp,
        "data_updated_at_ms": int(time.time() * 1000),
        "source": "live",
        "is_stale": False,
        "history_available": False,
        "raw_ok": True,
        "cache_expires_in": 0,
    }


@measured("query_data")
async def query_cross(ctx: AppContext, *, name: str, region: Optional[str], output_format: str) -> Dict[str, Any]:
    _validate_request_name(name)
    region_str = region.strip() if region else ""
    region_key = region_str or "AUTO"
    cache_key = f"cross:verified-v2:{name}:{region_key}"
    if output_format != "raw":
        cached, ttl = ctx.cross_cache.get_with_remaining_ttl(cache_key)
        if isinstance(cached, dict):
            age_ms = int(time.time() * 1000) - int(cached.get("data_updated_at_ms") or 0)
            if cached.get("identity_verified") is True and 0 <= age_ms < 60_000:
                return {**cached, "source": "cache", "cache_origin": "live",
                        "cache_expires_in": min(ttl, max(0, (60_000 - age_ms) // 1000))}
    try:
        raw = await ctx.so1_client.query_summoner(name, region_name=region_str or None)
        parsed = consume_cross_raw(raw)
        basic = validate_public_profile(name, region_str, parsed["basic"])
        rank, history = parsed["rank"], parsed["history"]
        with span("parse"):
            pretty = build_cross_pretty(
                name=name, region=region_str, basic=basic, rank=rank, history=history,
                errors=[], cache=ctx.cross_cache, logger=ctx.logger,
            )
        pretty.update(source="live", is_stale=False, snapshot_updated_at="",
                      data_updated_at_ms=int(time.time() * 1000), identity_verified=True,
                      cache_expires_in=min(ctx.config.cache_seconds, 60))
        if output_format == "raw":
            # Keep the response envelope, but expose only known game metrics
            # for other participants. Do not return their account identifiers.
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
            response = pretty
        ctx.cross_cache.set(cache_key, pretty)
        db_instance = ctx.ensure_db()
        if db_instance is not None:
            await upsert_cross_snapshot(
                db_instance, query_name=name, region=region_key, display_name=name,
                payload_pretty=pretty, payload_raw=None,
            )
        return response
    except (BattleAccessError, BattleIdentityError):
        # Invalidate the shared entry if an explicit fresh request detects
        # denial or wrong identity (e.g. a concurrent raw request).
        ctx.cross_cache.set(cache_key, None)
        raise
    except So1ClientError:
        ctx.cross_cache.set(cache_key, None)
        logger.warning("battle upstream rejected")
        # The legacy provider error cannot distinguish refusal from failure.
        # Do not revive historical data without a fresh authorization proof.
        raise RuntimeError("战绩查询暂不可用") from None
