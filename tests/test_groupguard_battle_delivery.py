import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.responses import JSONResponse, Response

from routers.groupguard_delivery import groupguard_query
from services.battle_delivery import battle_meta, format_battle_text, parse_battle_query_tail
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
                intent = parse_battle_query_tail(tail)
                self.assertEqual((intent.region, intent.view, intent.mode, intent.match_index), expected)
        for tail in ("第0场", "第16场", "第十六场", "海克斯 灵活", "列表 英雄",
                     "海克斯 时间", "未知大区", "x" * 129, "海克斯\n表现"):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                parse_battle_query_tail(tail)
        with self.assertRaises(ValueError):
            parse_battle_query_tail("艾欧尼亚", region="HN10")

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
