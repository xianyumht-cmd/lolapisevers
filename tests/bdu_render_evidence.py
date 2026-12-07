"""Render representative BDU fixtures and record PNG and delivery costs."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import inspect
import json
import math
import statistics
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from PIL import Image

from cache import TTLCache
from renderers.cross_image import build_bdu_image_response
from routers.groupguard_delivery import router
from services.battle_delivery import (
    BattleQueryIntent, battle_meta, format_battle_view_text, select_battle_view,
)
from services.cross_formatter import build_battle_v2
from services.cross_query_service import _cache_key, _state, query_cross
from services.query_delivery import image_delivery, success_envelope
from tests.test_bdu_identity import context, profile, upstream
from tests.test_bdu_model import game


GUIDANCE = (
    "内容：时间 / 列表 / 第N场 / 排位 / 英雄 / 表现 / 模式",
    "模式：海克斯 / 单双排 / 灵活 / 大乱斗 / 竞技场",
    "示例：查战绩 示例#12345 海克斯 表现",
    "选场：先查同一玩家、同一模式的列表，再输入第N场",
)
STATIC = {
    "champions": {"157": "亚索", "103": "阿狸", "222": "金克丝", "99": "拉克丝"},
    "items": {"3031": "无尽之刃", "3006": "狂战士胫甲", "3072": "饮血剑", "3036": "多米尼克领主的致意"},
    "runes": {"8005": "强攻", "9111": "凯旋", "9104": "传说：欢欣", "8014": "致命一击",
              "8139": "血之滋味", "8106": "终极猎人"},
}
NAME = "星界漫游者Fixture#12345"
LONG_NAME = "星河Café・Étoile" * 7 + "#青空42"
PEER_NAMES = ("纸鸢踏浪", "月光漫游", "Étoile", "霜花邮差", "North Wind", "青竹听雨")


def render_context():
    ctx = SimpleNamespace(cross_cache=TTLCache(), image_asset_cache=None)
    ctx.cross_cache.set("lol_static_zh_cn", STATIC)
    return ctx


def example_history():
    history = []
    for index in range(1, 16):
        queue = {1: 1700, 2: 420, 3: 2400, 4: 450, 0: 440}[index % 5]
        item = game(index, queue=queue, win=index % 3 != 0, fields={
            "assists": 12, "kills": 9, "deaths": 3, "totalDamageDealtToChampions": 31290,
            "totalDamageTaken": 15680, "goldEarned": 13729, "physicalDamageDealtToChampions": 26180,
            "magicDamageDealtToChampions": 1800, "trueDamageDealtToChampions": 3310,
            "item0": 3031, "item1": 3006, "item2": 3072, "item3": 3036,
            "item4": 0, "item5": 999998, "item6": None, "spell1Id": 4, "spell2Id": 32,
            "championID": [157, 103, 222, 99][index % 4],
            "perks": {"styles": [{"selections": [{"perk": key} for key in (8005, 9111, 9104, 8014)]},
                                  {"selections": [{"perk": key} for key in (8139, 8106)]}]},
        })
        item["gameDuration"] = 1524 + index
        players = item["participants"]
        for i in range(len(players), 24 if queue == 1700 else 10):
            players.append({"puuid": f"synthetic-peer-{i}", "championName": ("金克丝", "拉克丝", "布隆", "艾希")[i % 4]})
        for i, player in enumerate(players):
            player["teamId"] = 100 if i < 5 else 200
            if queue == 1700:
                player["playerSubteamId"] = i // 2 + 1
                player["subteamPlacement"] = i // 2 + 1
            if i < 1:
                continue
            player.update(championName=("金克丝", "拉克丝", "布隆", "艾希")[i % 4],
                          riotIdGameName=f"{PEER_NAMES[i % len(PEER_NAMES)]}{i}",
                          riotIdTagline=f"例{index:02}{i % 3}",
                          kills=5 + i % 4, deaths=i % 4, assists=i * 2,
                          totalDamageDealtToChampions=None if i % 4 == 0 and (queue != 2400 or i >= 5) else 4800 + i * 1980,
                          totalDamageTaken=5500 + i * 290, goldEarned=9800 + i * 110)
            if index == 3:
                if i == 1:
                    player.pop("riotIdGameName")
                elif i == 2:
                    player["riotIdTagline"] = None
                elif i == 3:
                    player.update(riotIdGameName=["malformed-fixture"], riotIdTagline="")
                elif i == 4:
                    player.update(riotIdGameName="＊＊＊", riotIdTagline="***")
                elif i == 5:
                    player.update(riotIdGameName="换行\n名", riotIdTagline="例01")
                elif i in (6, 7):
                    player.update(riotIdGameName="重复玩家", riotIdTagline="例42")
        if queue == 1700:
            item["gameMode"] = "CHERRY"
        history.append(item)
    return history


def payloads():
    ranks = {"queues": [
        {"queueType": "RANKED_SOLO_5x5", "tier": "DIAMOND", "rank": "IV", "leaguePoints": 41,
         "highestTier": "MASTER", "highestRank": "I", "previousSeasonEndTier": "EMERALD",
         "previousSeasonEndRank": "I", "wins": 63, "losses": 51},
        {"queueType": "RANKED_FLEX_SR", "tier": "PLATINUM", "rank": "II", "leaguePoints": 74,
         "highestTier": "EMERALD", "highestRank": "IV", "wins": 31},
    ]}
    history = example_history()
    riot_ids = {}
    # CI runs the same fixture script against the base and candidate sources.
    options = {"match_riot_ids": riot_ids} if "match_riot_ids" in inspect.signature(build_battle_v2).parameters else {}
    battle = {
        "battle_v2": build_battle_v2({"puuid": "self"}, ranks, history, STATIC, **options),
        "name": NAME, "region": "艾欧尼亚", "source": "live", "level": 163,
        "data_updated_at_ms": 1780000600000, "last_game_time_ms": 1780000015000,
        "history_available": True, "identity_verified": True,
    }
    for view in ("overview", "list", "ranked", "champions", "performance", "modes"):
        yield view, select_battle_view(battle, BattleQueryIntent(view=view), name=NAME), (
            GUIDANCE if view in {"overview", "list"} else ()
        )
    for mode in ("hextech", "solo", "aram", "arena", "flex"):
        row = next(row for row in battle["battle_v2"]["rows"] if row["mode"] == mode)
        match_key = row["platform_id"], row["match_id"]
        detail = select_battle_view(
            battle, BattleQueryIntent(view="match", mode=mode, match_index=1), name=NAME, match_key=match_key,
        )
        labels = riot_ids.get(match_key, ())
        detail["view_match_riot_ids"] = labels
        yield "match_" + mode, detail, ()
        if mode == "hextech":
            mixed_key = row["platform_id"], "3"
            mixed = select_battle_view(
                battle, BattleQueryIntent(view="match", mode=mode, match_index=3), name=NAME, match_key=mixed_key,
            )
            yield "match_mixed", {**mixed, "view_match_riot_ids": riot_ids.get(mixed_key, ())}, ()
            yield "match_long_id", {
                **detail, "name": LONG_NAME, "view_match_player": LONG_NAME,
                "view_match_riot_ids": (labels[0], LONG_NAME, *labels[2:]) if labels else (),
            }, ()
            yield "match_missing_id", {
                **detail, "name": "", "view_match_player": "", "view_match_riot_ids": (),
            }, ()
            yield "match_historical", {
                **detail, "source": "snapshot", "is_stale": True, "view_match_riot_ids": (),
                "snapshot_updated_at": "2026-12-06 12:30:00+08:00",
            }, ()


def latency(samples: list[float]) -> dict:
    return {
        "samples": len(samples), "median_ms": round(statistics.median(samples), 2),
        "p95_ms": round(sorted(samples)[math.ceil(len(samples) * .95) - 1], 2),
    }


async def measure_delivery(iterations: int) -> dict:
    """Exercise the real ASGI route with a deterministic 10 ms fake upstream."""
    game_name, tag = NAME.split("#")
    basic = profile(gameName=game_name, tagLine=tag, name=NAME, puuid="self",
                    _resolved_puuid="self", privacy="unknown")
    raw = upstream(basic, example_history())
    app = FastAPI()
    app.include_router(router)

    def reset():
        ctx = context(raw)
        ctx.cross_cache = render_context().cross_cache

        async def upstream_call(*args, **kwargs):
            await asyncio.sleep(.01)
            return raw

        ctx.so1_client.query_summoner.side_effect = upstream_call
        app.state.ctx = ctx
        return ctx

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as http:
        reset()
        request = {"protocol": "lol-query.v1", "feature": "battle", "request_id": "measured-route"}
        reply = await http.post("/api/v1/query", json={
            **request, "parameters": {"name": NAME, "view": "list", "mode": "hextech"}, "preferred": "text",
        })
        reply.raise_for_status()
        token = reply.json()["meta"]["battle_context"]
        match = {
            **request, "preferred": "image",
            "parameters": {"name": NAME, "view": "match", "mode": "hextech", "match_index": 1,
                           "battle_context": token},
        }

        async def query() -> int:
            result = await http.post("/api/v1/query", json=match)
            result.raise_for_status()
            if result.json()["delivery"]["segments"][0]["type"] != "image":
                raise RuntimeError("Expected an image from the battle route")
            return len(result.content)

        cold, warm = [], []
        for _ in range(iterations):
            ctx = reset()
            start = time.perf_counter()
            cold_bytes = await query()
            cold.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            warm_bytes = await query()
            warm.append((time.perf_counter() - start) * 1000)
            ctx.so1_client.query_summoner.assert_awaited_once()
            ctx.ensure_db.assert_not_called()
        ctx = reset()
        start = time.perf_counter()
        await asyncio.gather(*(query() for _ in range(8)))
        elapsed = time.perf_counter() - start
        ctx.so1_client.query_summoner.assert_awaited_once()
        ctx.ensure_db.assert_not_called()
        return {
            "cold": {**latency(cold), "response_bytes": cold_bytes},
            "warm": {**latency(warm), "response_bytes": warm_bytes},
            "eight_concurrent_elapsed_ms": round(elapsed * 1000, 2),
            "eight_concurrent_queries_per_second": round(8 / elapsed, 2),
            "eight_concurrent_upstream_calls": ctx.so1_client.query_summoner.await_count,
            "persistent_storage_opens": ctx.ensure_db.call_count,
        }


async def measure_storage() -> dict:
    game_name, tag = NAME.split("#")
    basic = profile(gameName=game_name, tagLine=tag, name=NAME, puuid="self",
                    _resolved_puuid="self", privacy="PUBLIC")
    ctx = context(upstream(basic, example_history()))
    ctx.cross_cache = render_context().cross_cache
    ctx.ensure_db.return_value = object()
    with patch("services.cross_query_service.upsert_cross_snapshot", new=AsyncMock()) as save:
        cached = await query_cross(ctx, name=NAME, region=None, output_format="pretty")
        await asyncio.gather(*_state(ctx).writes)
    snapshot = save.await_args.kwargs["payload_pretty"]
    _, live = _state(ctx).data.get(_cache_key(NAME, ""))
    labels = live.get("_match_riot_ids", {})
    return {
        "business_payload_json_bytes": len(JSONResponse(cached).body),
        "cached_riot_id_projection_json_bytes": len(JSONResponse(list(labels.items())).body),
        "snapshot_payload_json_bytes": len(JSONResponse(snapshot).body),
        "snapshot_raw_retained": save.await_args.kwargs["payload_raw"] is not None,
    }


def measure(output: Path, iterations: int):
    output.mkdir(parents=True, exist_ok=True)
    ctx = render_context()
    report = {}
    for case, payload, annotations in payloads():
        text = format_battle_view_text(payload)
        for _ in range(3):
            build_bdu_image_response(ctx, payload, text, annotations)
        elapsed = []
        cpu_start = time.process_time()
        for _ in range(iterations):
            start = time.perf_counter()
            result = build_bdu_image_response(ctx, payload, text, annotations)
            elapsed.append((time.perf_counter() - start) * 1000)
            if result.status_code != 200:
                raise RuntimeError(f"No {case} image")
        cpu_ms = (time.process_time() - cpu_start) * 1000
        (output / f"{case}.png").write_bytes(result.body)
        with Image.open(io.BytesIO(result.body)) as png:
            size = png.size
            encoding = png.mode
        delivery = image_delivery(result.body, mime_type="image/png", filename="battle-fixture.png")
        envelope = success_envelope(feature="battle", delivery=delivery, meta=battle_meta(payload, canonical=True),
                                    protocol="lol-query.v1", server_request_id="fixture-render-sample")
        report[case] = {
            **latency(elapsed), "dimensions": size, "png_mode": encoding, "png_bytes": len(result.body),
            "base64_bytes": 4 * math.ceil(len(result.body) / 3),
            "response_bytes": len(JSONResponse(envelope).body),
            "cpu_ms_per_render": round(cpu_ms / iterations, 2),
            "cpu_percent_of_one_core": round(100 * cpu_ms / sum(elapsed), 1),
        }
        print(case, report[case], flush=True)
    summary = {
        "views": report,
        "controlled_match_route": asyncio.run(measure_delivery(min(iterations, 20))),
        "storage": asyncio.run(measure_storage()),
    }
    with contextlib.suppress(ImportError):
        import resource

        summary["peak_process_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    (output / "measurements.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--iterations", type=int, default=30, choices=range(1, 501), metavar="1..500")
    args = parser.parse_args()
    measure(args.output, args.iterations)
