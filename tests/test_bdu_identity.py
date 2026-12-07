import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from cache import TTLCache
from services.cross_formatter import BattleIdentityError, validate_battle_identity, verified_match_player
from services.cross_query_service import query_cross, query_cross_time, _state, _identity_binding
from services.lol_static import format_last_game_activity, last_game_timestamp_ms
from so1_client import LEGACY_BASIC_URL, LEGACY_RANKED_URL, LEGACY_HISTORY_URL, So1ClientError


def profile(**changes):
    return {
        "gameName": "Fixture", "tagLine": "12345", "name": "Fixture#12345",
        "puuid": "target", "_resolved_puuid": "target", "_resolved_server_id": "HN1",
        "privacy": "PUBLIC", **changes,
    }


def upstream(basic=None, history=None):
    return {
        LEGACY_BASIC_URL: {"success": True, "data": profile() if basic is None else basic},
        LEGACY_RANKED_URL: {"success": True, "data": {"queues": []}},
        LEGACY_HISTORY_URL: {"success": True, "data": [] if history is None else history},
    }


def context(raw):
    return SimpleNamespace(so1_client=SimpleNamespace(query_summoner=AsyncMock(return_value=raw)),
                           cross_cache=TTLCache(ttl_seconds=300), logger=Mock(),
                           config=SimpleNamespace(cache_seconds=300),
                           ensure_db=Mock(return_value=None))


class BattleIdentityTests(unittest.IsolatedAsyncioTestCase):
    def test_identity_independent_of_metadata(self):
        self.assertEqual(validate_battle_identity("Fixture#12345", "艾欧尼亚", profile())["puuid"], "target")
        absent = profile()
        absent.pop("privacy")
        for basic in (profile(privacy="PRIVATE"), profile(privacy=None), profile(privacy="UNKNOWN"), absent):
            self.assertEqual(validate_battle_identity("Fixture#12345", "", basic)["puuid"], "target")
        for change in ({"_resolved_puuid": "wrong"}, {"tagLine": "99999"}, {"_resolved_server_id": ""}):
            with self.assertRaises(BattleIdentityError):
                validate_battle_identity("Fixture#12345", "", profile(**change))
        with self.assertRaises(BattleIdentityError):
            validate_battle_identity("Fixture#12345", "HN10", profile())
        with self.assertRaises(BattleIdentityError):
            verified_match_player({"participants": [{"puuid": "wrong", "riotIdGameName": "Fixture",
                                                    "riotIdTagline": "12345"}]}, "target")
        with self.assertRaises(BattleIdentityError):
            verified_match_player({"participants": [{"puuid": "target"}, {"puuid": "target"}]}, "target")

    async def test_wrong_participant_never_publishes(self):
        for raw, error in (
            (upstream(history=[{"participants": [{"puuid": "wrong"}]}]), BattleIdentityError),
            (upstream(profile(tagLine="wrong")), BattleIdentityError),
        ):
            ctx = context(raw)
            with self.assertRaises(error):
                await query_cross(ctx, name="Fixture#12345", region=None, output_format="raw")
            self.assertEqual(len(_state(ctx).data), 0)
            ctx.ensure_db.assert_not_called()
            ctx.so1_client.query_summoner.assert_awaited_once()

    async def test_shared_presentation_cache_and_no_raw_snapshot(self):
        from tests.test_bdu_model import game

        history = [game(index, fields={"puuid": "target"}) for index in (1, 2)]
        for index, match in enumerate(history, 1):
            match["participants"][1].update(riotIdGameName=f"FixturePeer{index}", riotIdTagline="TAG")
        ctx = context(upstream(history=history))
        ctx.ensure_db.return_value = Mock()
        with patch("services.cross_formatter.get_static_lol_data", return_value={}), patch(
            "services.cross_query_service.upsert_cross_snapshot", new=AsyncMock()
        ) as save:
            data, image = await asyncio.gather(
                query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty"),
                query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty",
                            image_match_key=("HN1", "1")),
            )
            cached = await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty",
                                       image_match_key=("HN1", "2"))
            wrong_server = await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty",
                                             image_match_key=("OTHER", "1"))
            if _state(ctx).writes:
                await asyncio.gather(*list(_state(ctx).writes))
        self.assertTrue(data["identity_verified"])
        self.assertEqual(cached["source"], "cache")
        self.assertLessEqual(cached["cache_expires_in"], 60)
        self.assertEqual(image["view_match_riot_ids"], ("", "FixturePeer1#TAG", "", "", ""))
        self.assertEqual(cached["view_match_riot_ids"], ("", "FixturePeer2#TAG", "", "", ""))
        for payload in (data, wrong_server, save.await_args.kwargs["payload_pretty"]):
            self.assertNotIn("view_match_riot_ids", payload)
            self.assertNotIn("_match_riot_ids", payload)
            self.assertNotIn("FixturePeer", repr(payload))
        ctx.so1_client.query_summoner.assert_awaited_once()
        self.assertIsNone(save.await_args.kwargs["payload_raw"])

    def test_last_game_not_revision(self):
        self.assertIsNone(last_game_timestamp_ms({"revisionDate": 1780000000000}))
        self.assertIsNone(last_game_timestamp_ms({"lastGameDate": 1780000000}))
        self.assertIsNone(last_game_timestamp_ms({"lastGameDate": True}))
        self.assertEqual(format_last_game_activity(1780000000000), "2026-05-29 04:26:40")

    async def test_time_does_not_format_history_or_write_snapshot(self):
        ctx = context(upstream())
        ctx.so1_client.query_profile = AsyncMock(return_value=profile(lastGameDate=1780000000000))
        data = await query_cross_time(ctx, name="Fixture#12345", region=None)
        self.assertEqual(data["last_game_time_ms"], 1780000000000)
        ctx.so1_client.query_profile.assert_awaited_once()
        ctx.so1_client.query_summoner.assert_not_awaited()
        ctx.ensure_db.assert_not_called()
        _state(ctx).activity = TTLCache(ttl_seconds=0)
        ctx.so1_client.query_profile.return_value = profile(privacy="UNKNOWN", lastGameDate=1780000000000)
        self.assertEqual((await query_cross_time(ctx, name="Fixture#12345", region=None))["last_game_time_ms"], 1780000000000)

    async def test_ambiguous_refusal_cannot_revive_old_snapshot(self):
        ctx = context(upstream())
        ctx.so1_client.query_summoner.side_effect = So1ClientError("fixture refusal")
        with self.assertRaisesRegex(RuntimeError, "战绩查询暂不可用"):
            await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty")
        ctx.ensure_db.assert_not_called()


    async def test_same_identity_concurrent_formats_share_one_fetch(self):
        ctx = context(upstream())
        gate = asyncio.Event()
        async def delayed(*args, **kwargs):
            await gate.wait()
            return upstream()
        ctx.so1_client.query_summoner.side_effect = delayed
        a = asyncio.create_task(query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty"))
        b = asyncio.create_task(query_cross(ctx, name="fixture#12345", region=None, output_format="image"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gate.set()
        first, second = await asyncio.gather(a, b)
        self.assertEqual(first["last_online_time"], second["last_online_time"])
        ctx.so1_client.query_summoner.assert_awaited_once()
        if _state(ctx).writes:
            await asyncio.gather(*list(_state(ctx).writes))

    async def test_partial_without_verified_snapshot_preserves_current_activity(self):
        raw = upstream(profile(lastGameDate=1780000000000))
        raw[LEGACY_HISTORY_URL] = {"success": False, "recoverable_history_failure": True}
        ctx = context(raw)
        data = await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty")
        self.assertFalse(data["history_available"])
        self.assertFalse(data["is_stale"])
        self.assertEqual(data["last_game_time_ms"], 1780000000000)
        self.assertIsNone(data["avg_kda_recent"])
        self.assertEqual(len(_state(ctx).data), 0)
        ctx.ensure_db.assert_not_called()

    async def test_partial_snapshot_requires_fresh_matching_binding(self):
        raw = upstream(profile(lastGameDate=1780000000000))
        raw[LEGACY_HISTORY_URL] = {"success": False, "recoverable_history_failure": True}
        for binding, expect_stale in (("wrong", False), (_identity_binding(profile()), True)):
            ctx = context(raw)
            ctx.db = Mock()
            snapshot = {"is_success": True, "payload_pretty": {
                "identity_verified": True, "snapshot_identity_binding": binding,
                "battle_v2": {"version": 2, "rows": [], "ranked": []},
                "data_updated_at_ms": int(time.time() * 1000) - 60_000,
            }}
            with patch("services.cross_query_service.get_cross_snapshot",
                       new=AsyncMock(return_value=snapshot)):
                data = await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty")
            self.assertEqual(data["is_stale"], expect_stale)
            self.assertEqual(data["last_game_time_ms"], 1780000000000)


    async def test_fresh_denial_invalidates_cached_aliases_and_activity(self):
        ctx = context(upstream())
        with patch("services.cross_formatter.get_static_lol_data", return_value={}):
            await query_cross(ctx, name="Fixture#12345", region="HN1", output_format="pretty")
            await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty")
            ctx.so1_client.query_summoner.side_effect = So1ClientError("upstream refusal")
            with self.assertRaisesRegex(RuntimeError, "战绩查询暂不可用"):
                await query_cross(ctx, name="fixture#12345", region=None, output_format="raw")
            self.assertEqual(len(_state(ctx).data), 0)
            with self.assertRaises(So1ClientError):
                await query_cross_time(ctx, name="Fixture#12345", region="艾欧尼亚")
            self.assertEqual(len(_state(ctx).activity), 0)
            if _state(ctx).writes:
                await asyncio.gather(*list(_state(ctx).writes))


    async def test_successful_live_response_metadata_does_not_change_projection(self):
        from tests.test_bdu_model import game
        absent = profile()
        absent.pop("privacy")
        for basic in (profile(privacy="PRIVATE"), profile(privacy=None), profile(privacy="UNKNOWN"), absent):
            with self.subTest(metadata=basic.get("privacy")):
                row = game(1, fields={"puuid": "target"})
                ctx = context(upstream(basic=basic, history=[row]))
                data = await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty")
                self.assertTrue(data["identity_verified"])
                self.assertEqual(data["battle_v2"]["summary"]["count"], 1)
                self.assertEqual(data["battle_v2"]["rows"][0]["match_id"], "1")
                image_data = await query_cross(ctx, name="Fixture#12345", region=None, output_format="image")
                from services.battle_delivery import BattleQueryIntent, select_battle_view, format_battle_view_text
                from renderers.cross_image import build_bdu_image_response
                view = select_battle_view(image_data, BattleQueryIntent(), name="Fixture#12345")
                image = build_bdu_image_response(ctx, view, format_battle_view_text(view))
                self.assertEqual(image.status_code, 200)
                self.assertEqual(image.media_type, "image/png")
                self.assertTrue(bytes(image.body).startswith(b"\x89PNG\r\n\x1a\n"))
                raw = await query_cross(ctx, name="Fixture#12345", region=None, output_format="raw")
                self.assertEqual(raw["history"][0]["gameId"], 1)
                self.assertEqual(raw["history"][0]["participants"][0]["puuid"], "target")
                self.assertNotIn("puuid", raw["history"][0]["participants"][1])
                ctx.ensure_db.assert_not_called()

    async def test_explicit_failed_history_with_embedded_data_is_not_delivered(self):
        from tests.test_bdu_model import game
        raw = upstream()
        raw[LEGACY_HISTORY_URL] = {
            "success": False, "data": [game(1, fields={"puuid": "target"})],
            "error": {"errCode": "ERR_FORBIDDEN"},
        }
        ctx = context(raw)
        with patch("services.cross_query_service.get_cross_snapshot", new=AsyncMock()) as read:
            with self.assertRaisesRegex(RuntimeError, "战绩查询暂不可用"):
                await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty")
            read.assert_not_awaited()
        self.assertEqual(len(_state(ctx).data), 0)

    async def test_unverified_metadata_never_revives_historical_history(self):
        raw = upstream(profile(privacy="PRIVATE", lastGameDate=1780000000000))
        raw[LEGACY_HISTORY_URL] = {"success": False, "recoverable_history_failure": True}
        ctx = context(raw)
        ctx.db = Mock()
        with patch("services.cross_query_service.get_cross_snapshot", new=AsyncMock()) as read:
            result = await query_cross(ctx, name="Fixture#12345", region=None, output_format="pretty")
            read.assert_not_awaited()
        self.assertFalse(result["history_available"])
        self.assertFalse(result["is_stale"])


    async def test_live_time_metadata_does_not_change_timestamp(self):
        for value in ("PUBLIC", "PRIVATE", "UNKNOWN", None):
            ctx = context(upstream())
            ctx.so1_client.query_profile = AsyncMock(return_value=profile(
                privacy=value, lastGameDate=1780000000000
            ))
            result = await query_cross_time(ctx, name="Fixture#12345", region=None)
            self.assertEqual(result["last_game_time_ms"], 1780000000000)
            ctx.so1_client.query_summoner.assert_not_awaited()
            ctx.ensure_db.assert_not_called()
