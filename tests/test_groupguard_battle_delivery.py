import base64
import json
import unittest
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock, patch

from fastapi.responses import JSONResponse, Response

from routers.groupguard_delivery import groupguard_query
from services.battle_delivery import battle_meta, format_battle_text, select_battle_view
from services.groupguard_protocol import parse_legacy_battle_tail
from services.query_delivery import DELIVERY_PROTOCOL


def request_with_ctx(ctx=None):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(ctx=ctx if ctx is not None else object())),
        headers={},
    )


def decode(response):
    return json.loads(bytes(response.body).decode("utf-8"))


BATTLE_PAYLOAD = {
    "name": "测试玩家#12345",
    "region": "艾欧尼亚",
    "level": 123,
    "rank": "钻石 IV 25 LP",
    "ranked_queues": [],
    "last_online_time": "2026-07-29 18:00:00",
    "winrate_recent": "60.0%",
    "avg_kda_recent": 4.25,
    "recent_matches": [
        {
            "game_time": "2026-07-29 17:30:00",
            "champion": "亚索",
            "kills": 10,
            "deaths": 2,
            "assists": 8,
            "kda": 9.0,
            "win": True,
            "duration": 1800,
            "queue": "单双排",
        }
    ],
    "source": "live",
    "is_stale": False,
    "snapshot_updated_at": "",
    "cache_expires_in": 300,
}


class GroupGuardBattleDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_battle_auto_returns_service_rendered_image(self):
        image = b"\x89PNG\r\nbattle-image"
        with patch(
            "routers.groupguard_delivery.query_cross",
            new=AsyncMock(return_value=BATTLE_PAYLOAD),
        ) as query, patch(
            "routers.groupguard_delivery._render_feature_image",
            new=AsyncMock(return_value=Response(content=image, media_type="image/png")),
        ):
            response = await groupguard_query(
                request_with_ctx(),
                {
                    "feature": "battle",
                    "parameters": {"name": "测试玩家#12345", "region": "艾欧尼亚"},
                    "preferred": "auto",
                    "capabilities": {"image": True, "text": True, "forward": True},
                    "request_id": "plugin-battle-001",
                },
            )

        query.assert_awaited_once_with(
            unittest.mock.ANY,
            name="测试玩家#12345",
            region="艾欧尼亚",
            output_format="pretty",
            image_match_key=None,
        )
        body = decode(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["protocol"], DELIVERY_PROTOCOL)
        self.assertTrue(body["ok"])
        self.assertEqual(body["feature"], "battle")
        segment = body["delivery"]["segments"][0]
        self.assertEqual(segment["type"], "image")
        self.assertEqual(base64.b64decode(segment["data"]), image)
        self.assertEqual(body["meta"]["player"]["name"], "测试玩家#12345")
        self.assertNotIn("recent_matches", body)

    async def test_battle_image_failure_falls_back_to_service_text(self):
        with patch(
            "routers.groupguard_delivery.query_cross",
            new=AsyncMock(return_value=BATTLE_PAYLOAD),
        ), patch(
            "routers.groupguard_delivery._render_feature_image",
            new=AsyncMock(
                return_value=JSONResponse(status_code=500, content={"error": "secret renderer path"})
            ),
        ):
            response = await groupguard_query(
                request_with_ctx(),
                {
                    "feature": "查战绩",
                    "parameters": {"player_id": "测试玩家#12345", "region": "艾欧尼亚"},
                    "preferred": "image",
                    "capabilities": {"image": True, "text": True, "forward": True},
                },
            )

        body = decode(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["feature"], "battle")
        self.assertEqual(body["delivery"]["segments"][0]["type"], "text")
        self.assertIn("战绩查询｜测试玩家#12345", body["delivery"]["segments"][0]["text"])
        self.assertIn("1. 胜利｜亚索", body["delivery"]["segments"][0]["text"])
        self.assertEqual(body["meta"]["delivery_fallback"], "image_render_failed")
        self.assertNotIn("secret renderer path", str(body))

    async def test_battle_requires_player_name(self):
        response = await groupguard_query(
            request_with_ctx(),
            {"feature": "battle", "parameters": {}, "preferred": "text"},
        )
        body = decode(response)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "invalid_query")
        self.assertIn("玩家ID", body["error"]["user_message"])

    async def test_bdu_help_does_not_query_or_render(self):
        with patch("routers.groupguard_delivery.query_cross", new=AsyncMock()) as query, patch(
            "routers.groupguard_delivery._render_feature_image", new=AsyncMock()
        ) as render:
            response = await groupguard_query(request_with_ctx(), {
                "feature": "battle", "parameters": {"query_tail": "帮助"},
                "preferred": "image", "capabilities": {"text": True, "image": True},
            })
        query.assert_not_awaited()
        render.assert_not_awaited()
        body = decode(response)
        self.assertTrue(body["ok"])
        self.assertEqual(body["meta"]["battle_query_version"], 1)
        self.assertEqual(body["delivery"]["segments"][0]["type"], "text")
        self.assertIn("时间", body["delivery"]["segments"][0]["text"])

    async def test_bdu_invalid_context_and_unknown_suffix_never_fall_through(self):
        with patch("routers.groupguard_delivery.query_cross", new=AsyncMock()) as query:
            for tail in ("第3场", "不存在的后缀"):
                response = await groupguard_query(request_with_ctx(), {
                    "feature": "battle",
                    "parameters": {"name": "测试玩家#12345", "query_tail": tail},
                })
                self.assertEqual(response.status_code, 400)
                self.assertFalse(decode(response)["ok"])
        query.assert_not_awaited()

    async def test_bdu_time_is_text_only(self):
        with patch("routers.groupguard_delivery.query_cross_time", new=AsyncMock(
            return_value={**BATTLE_PAYLOAD, "last_game_time_ms": 1790000000000}
        )) as query, patch("routers.groupguard_delivery._render_feature_image",
                           new=AsyncMock()) as render:
            response = await groupguard_query(request_with_ctx(), {
                "feature": "battle",
                "parameters": {"name": "测试玩家#12345", "query_tail": "时间"},
                "preferred": "image", "capabilities": {"text": True, "image": True},
            })
        query.assert_awaited_once_with(unittest.mock.ANY, name="测试玩家#12345", region=None)
        render.assert_not_awaited()
        body = decode(response)
        self.assertTrue(body["ok"])
        self.assertEqual(body["meta"]["battle_query_version"], 1)
        segment = body["delivery"]["segments"][0]
        self.assertEqual(segment["type"], "text")
        self.assertIn("最后对局", segment["text"])

    def test_bdu_tail_parser(self):
        for tail, expected in [
            ("", ("", "overview", "", None)),
            ("艾欧尼亚", ("HN1", "overview", "", None)),
            ("黑色玫瑰 海克斯 第三场", ("HN10", "match", "hextech", 3)),
            ("单双排 英雄", ("", "champions", "solo", None)),
            ("第15场", ("", "match", "", 15)),
            ("时间", ("", "time", "", None)),
        ]:
            with self.subTest(tail=tail):
                intent = parse_legacy_battle_tail(tail)
                self.assertEqual((intent.region, intent.view, intent.mode, intent.match_index), expected)
        for tail in ("第0场", "第16场", "第十六场", "海克斯 灵活", "列表 英雄",
                     "海克斯 时间", "未知大区", "x" * 129, "海克斯\n表现"):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                parse_legacy_battle_tail(tail)
        with self.assertRaises(ValueError):
            parse_legacy_battle_tail("艾欧尼亚", region="HN10")

    def test_snapshot_text_and_meta_are_channel_neutral(self):
        payload = {
            **BATTLE_PAYLOAD,
            "source": "snapshot",
            "is_stale": True,
            "snapshot_updated_at": "2026-07-29 17:00:00",
        }
        text = format_battle_text(payload)
        meta = battle_meta(payload)
        self.assertIn("正在使用历史快照", text)
        self.assertTrue(meta["stale"])
        self.assertEqual(meta["source"], "snapshot")
        self.assertNotIn("OneBot", text)
        self.assertNotIn("CQ:", text)


if __name__ == "__main__":
    unittest.main()


class CanonicalBattleQueryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from routers.groupguard_delivery import router
        from services.cross_formatter import build_battle_v2
        from tests.test_bdu_model import game

        app = FastAPI()
        app.state.ctx = SimpleNamespace()
        app.include_router(router)
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.payload = {
            **BATTLE_PAYLOAD,
            "battle_v2": build_battle_v2({"puuid": "self"}, {}, [game(i) for i in range(1, 16)], {}),
        }
        self.query = AsyncMock(return_value=self.payload)
        patcher = patch("routers.groupguard_delivery.query_cross", self.query)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def post(self, *, parameters=None, **overrides):
        return await self.client.post("/api/v1/query", json={
            "protocol": "lol-query.v1", "feature": "battle", "request_id": "desktop-client-01",
            "parameters": {"name": "Fixture#12345", **(parameters or {})},
            "preferred": "structured", **overrides,
        })

    async def test_discovery_and_structured_views_from_generic_consumer(self):
        discovery = await self.client.get("/api/v1/query/capabilities")
        self.assertEqual(discovery.status_code, 200)
        self.assertEqual(discovery.headers["cache-control"], "max-age=300")
        caps = discovery.json()
        self.assertIn("lol-query.v1", caps["protocols"])
        self.assertEqual(set(caps["features"]), {"battle", "aram", "shard", "lolban", "scammer", "peer", "dynamic"})
        for view in ("overview", "list", "ranked", "champions", "performance", "modes"):
            with self.subTest(view=view):
                answer = await self.post(parameters={"view": view})
                body = answer.json()
                self.assertEqual(answer.status_code, 200, body)
                self.assertEqual(body["client_request_id"], "desktop-client-01")
                self.assertTrue(body["request_id"])
                self.assertEqual(body["protocol"], "lol-query.v1")
                self.assertEqual(body["meta"]["count"], 15)
                self.assertEqual(body["result"]["view"], view)
                self.assertNotIn('"platform_id"', answer.text)
                self.assertNotIn('"puuid"', answer.text)
        filtered = await self.post(parameters={"mode": "hextech", "view": "performance", "region": "HN1"})
        self.assertEqual(filtered.json()["result"]["modes"]["hextech"]["count"], 15)
        self.assertEqual(filtered.json()["meta"]["mode"], "hextech")
        self.query.assert_awaited_with(
            unittest.mock.ANY, name="Fixture#12345", region="HN1", output_format="pretty", image_match_key=None,
        )

    async def test_legacy_and_canonical_share_data_and_text_projection(self):
        prior = await self.client.post("/api/v1/groupguard/query", json={
            "feature": "battle", "parameters": {"name": "Fixture#12345", "query_tail": "海克斯 表现"},
            "preferred": "forward",
        })
        current = await self.post(parameters={"mode": "hextech", "view": "performance"}, preferred="forward")
        self.assertEqual(prior.status_code, 200)
        self.assertEqual(current.status_code, 200)
        self.assertEqual(prior.json()["meta"]["battle_query_version"], 1)
        self.assertEqual(prior.json()["delivery"], current.json()["delivery"])
        self.assertEqual(self.query.await_count, 2)
        self.assertEqual(self.query.await_args_list[0], self.query.await_args_list[1])

    async def test_match_context_expiry_and_reordered_history(self):
        from cache import TTLCache
        from services.cross_formatter import build_battle_v2
        from tests.test_bdu_model import game

        with patch("services.battle_delivery._BATTLE_CONTEXTS", TTLCache(ttl_seconds=300, max_size=8)):
            listed = await self.post(parameters={"view": "list", "mode": "hextech"})
            token = listed.json()["meta"]["battle_context"]
            params = {"view": "match", "mode": "hextech", "match_index": 3, "battle_context": token}
            self.query.return_value = {
                **self.payload,
                "battle_v2": build_battle_v2({"puuid": "self"}, {}, [game(i) for i in range(2, 17)], {}),
            }
            with patch("routers.groupguard_delivery.select_battle_view", wraps=select_battle_view) as select:
                matched = await self.post(parameters=params)
                self.assertEqual(matched.status_code, 200)
                self.assertEqual(select.call_args.kwargs["match_key"], ("HN1", "13"))
            self.assertEqual(matched.json()["result"]["match_index"], 3)
            with patch("cache.time", SimpleNamespace(monotonic=lambda: time.monotonic() + 301)):
                stale = await self.post(parameters=params)
            self.assertEqual(stale.status_code, 400)
            self.assertEqual(stale.json()["error"]["code"], "invalid_battle_context")
        self.assertEqual(self.query.await_count, 2)

    async def test_time_and_unavailable_history_are_explicit(self):
        activity = {**BATTLE_PAYLOAD, "last_game_time_ms": 1790000000000}
        with patch("routers.groupguard_delivery.query_cross_time", AsyncMock(return_value=activity)) as query:
            timed = await self.post(parameters={"view": "time"})
            self.assertEqual(timed.json()["result"]["last_game_time_ms"], 1790000000000)
            query.assert_awaited_once()
        self.query.assert_not_awaited()
        self.query.return_value = {**self.payload, "history_available": False}
        partial = await self.post()
        self.assertIsNone(partial.json()["result"]["summary"])
        self.assertFalse(partial.json()["result"]["history_available"])
        unavailable = await self.post(parameters={"view": "list"})
        self.assertFalse(unavailable.json()["ok"])

    async def test_annotations_are_bounded_and_isolated_from_shared_payload(self):
        import hashlib
        import io
        from PIL import Image
        from renderers.image_utils import encode_png_limited

        def image(response):
            output = response.json()["delivery"]["segments"][0]
            content = base64.b64decode(output["data"], validate=True)
            self.assertEqual(hashlib.sha256(content).hexdigest(), output["sha256"])
            self.assertEqual(len(content), output["bytes"])
            return content

        for source, stale in (("live", False), ("cache", False), ("snapshot", True)):
            with self.subTest(source=source):
                self.payload.update(source=source, is_stale=stale, snapshot_updated_at="2026-12-06T00:00:00Z")
                with patch("renderers.cross_image.encode_png_limited", wraps=encode_png_limited) as encode:
                    plain = await self.post(preferred="image")
                    first = await self.post(preferred="image", annotations={"lines": ["First consumer note"]})
                    second = await self.post(preferred="image", annotations={"lines": ["Second consumer note"]})
                pixels = (0, 0, 820, 750)
                business = [call.args[0].crop(pixels).tobytes() for call in encode.call_args_list]
                self.assertEqual(len(set(business)), 1)
                images = [image(response) for response in (plain, first, second)]
                self.assertEqual(len(set(images)), 3)
                with Image.open(io.BytesIO(images[0])) as baseline, Image.open(io.BytesIO(images[1])) as annotated:
                    self.assertEqual(baseline.width, annotated.width)
                    self.assertGreater(annotated.height, baseline.height)
                self.assertLessEqual(max(map(len, images)), 100 * 1024)
                self.assertEqual(first.json()["meta"]["source"], source)
                self.assertEqual(first.json()["meta"]["stale"], stale)
                self.assertNotIn("annotations", self.payload)

    async def test_invalid_inputs_are_rejected_before_query(self):
        cases = (
            ({"parameters": {"query_tail": "时间"}}, "invalid_query"),
            ({"parameters": {"view": "帮助"}}, "invalid_query"),
            ({"parameters": {"view": "time", "mode": "hextech"}}, "invalid_query"),
            ({"parameters": {"view": "match", "match_index": True, "battle_context": "A" * 32}}, "invalid_query"),
            ({"parameters": {"view": "list", "battle_context": "A" * 32}}, "invalid_query"),
            ({"parameters": {"region": "艾欧尼亚"}}, "invalid_query"),
            ({"preferred": "html"}, "invalid_query"),
            ({"preferred": "image", "capabilities": {"image": "true"}}, "invalid_query"),
            ({"preferred": "image", "annotations": {"lines": ["a"] * 7}}, "invalid_query"),
            ({"preferred": "image", "annotations": {"lines": ["a" * 41]}}, "invalid_query"),
            ({"preferred": "image", "annotations": {"lines": ["a\u202eb"]}}, "invalid_query"),
            ({"preferred": "image", "annotations": {"url": "https://example.invalid"}}, "invalid_query"),
            ({"protocol": "lol-query.v99"}, "unsupported_contract"),
            ({"feature": "查战绩"}, "unsupported_feature"),
        )
        for payload, code in cases:
            with self.subTest(payload=payload):
                answer = await self.post(**payload)
                self.assertEqual(answer.status_code, 400, answer.text)
                self.assertEqual(answer.json()["error"]["code"], code)
        invalid = await self.client.post("/api/v1/query", content=b'{"feature":')
        self.assertEqual(invalid.json()["error"]["code"], "invalid_request")
        oversized = await self.client.post("/api/v1/query", content=b" " * (512 * 1024 + 1))
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(oversized.json()["error"]["code"], "request_too_large")
        self.query.assert_not_awaited()

    async def test_refusal_and_identity_failures_cannot_return_data(self):
        from services.cross_formatter import BattleAccessError, BattleIdentityError

        for failure, code in ((BattleAccessError(), "permission_denied"), (BattleIdentityError(), "identity_mismatch")):
            self.query.side_effect = failure
            result = await self.post()
            self.assertEqual(result.json()["error"]["code"], code)
            self.assertNotIn("result", result.json())
            self.assertFalse(result.json()["retry"]["allowed"])
