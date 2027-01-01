from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cache import TTLCache
from core.config import load_config, normalize_wegame_gateway_url
from lanzou_update_push_api_server import config_facade, management
from services.cross_query_service import _state, query_cross, query_cross_time
from services.wegame_gateway_client import (
    LEGACY_BASIC_URL,
    LEGACY_HISTORY_URL,
    LEGACY_RANKED_URL,
    WEGAME_PROVIDER_FIELD,
    WEGAME_PROVIDER_VALUE,
    HybridSo1Client,
    WeGameGatewayError,
    WeGameSo1Adapter,
    wrap_so1_with_wegame_fallback,
)
from so1_client import So1ClientError
from tests.test_bdu_model import game


def legacy_basic(**changes):
    basic = {
        "puuid": "target",
        "gameName": "Fixture",
        "tagLine": "12345",
        "name": "Fixture#12345",
        "_resolved_puuid": "target",
        "_resolved_server_id": "HN1",
        "privacy": "PUBLIC",
    }
    basic.update(changes)
    return basic


def gateway_payload(history=None, basic=None):
    return {
        "name": "Fixture#12345",
        "region": "HN1",
        "basic": legacy_basic() if basic is None else basic,
        "ranked": {"queues": []},
        "history": [] if history is None else history,
    }


def legacy_raw(basic=None, history=None):
    return {
        LEGACY_BASIC_URL: {"success": True, "data": legacy_basic() if basic is None else basic},
        LEGACY_RANKED_URL: {"success": True, "data": {"queues": []}},
        LEGACY_HISTORY_URL: {"success": True, "data": [] if history is None else history},
    }


class FakeGateway:
    def __init__(self, payload=None, error=None):
        self.payload = gateway_payload() if payload is None else payload
        self.error = error
        self.cross_raw_calls = []
        self.basic_calls = []

    def cross_raw(self, name, region=None, details=True):
        self.cross_raw_calls.append((name, region, details))
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.payload)

    def basic(self, name, region=None):
        self.basic_calls.append((name, region))
        if self.error is not None:
            raise self.error
        payload = copy.deepcopy(self.payload)
        return {"name": name, "region": region or "", "basic": payload["basic"], "source": "wegame"}


class FailingPrimary:
    async def query_summoner(self, summoner_name, region_name=None):
        raise So1ClientError("simulated outage")


class OkPrimary:
    def __init__(self):
        self.calls = 0

    async def query_summoner(self, summoner_name, region_name=None):
        self.calls += 1
        return legacy_raw(history=[{"gameId": 1}])


class UnusablePayloadPrimary:
    async def query_summoner(self, summoner_name, region_name=None):
        raw = legacy_raw()
        raw[LEGACY_HISTORY_URL] = {"success": False, "error": {"errCode": "ERR_FORBIDDEN"}}
        return raw


class FailingProfilePrimary:
    async def query_profile(self, summoner_name, region_name=None):
        raise So1ClientError("profile outage")


class WeGameFallbackConfigTests(unittest.TestCase):
    def test_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            config = load_config()
        self.assertEqual(config.wegame_gateway_url, "")
        self.assertEqual(config.wegame_gateway_token, "")
        self.assertEqual(config.wegame_gateway_timeout, 60)
        self.assertEqual(config.wegame_fallback_timeout, 45)

    def test_url_and_timeouts_are_validated_and_normalized(self):
        env = {
            "WEGAME_GATEWAY_URL": " HTTP://127.0.0.1:5010/ ",
            "WEGAME_GATEWAY_TOKEN": "  secret-token  ",
            "WEGAME_GATEWAY_TIMEOUT": "30",
            "WEGAME_FALLBACK_TIMEOUT": "12",
        }
        with patch.dict(os.environ, env, clear=True):
            config = load_config()
        self.assertEqual(config.wegame_gateway_url, "http://127.0.0.1:5010")
        self.assertEqual(config.wegame_gateway_token, "secret-token")
        self.assertEqual(config.wegame_gateway_timeout, 30)
        self.assertEqual(config.wegame_fallback_timeout, 12)

    def test_url_rejects_credentials_query_and_invalid_scheme(self):
        for value in (
            "ftp://127.0.0.1:5010",
            "http://user:pass@127.0.0.1:5010",
            "http://127.0.0.1:5010/?token=secret",
            "http://127.0.0.1:99999",
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "WEGAME_GATEWAY_URL"):
                    normalize_wegame_gateway_url(value)

    def test_enabled_url_requires_token_without_echoing_secrets(self):
        env = {"WEGAME_GATEWAY_URL": "http://192.168.3.10:5010", "WEGAME_GATEWAY_TOKEN": "  "}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, "WEGAME_GATEWAY_TOKEN") as error:
                load_config()
        self.assertNotIn("secret", str(error.exception))

    def test_invalid_timeouts_are_rejected(self):
        env = {
            "WEGAME_GATEWAY_URL": "http://127.0.0.1:5010",
            "WEGAME_GATEWAY_TOKEN": "fixture-token",
            "WEGAME_FALLBACK_TIMEOUT": "not-an-int",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, "WEGAME_FALLBACK_TIMEOUT"):
                load_config()


class WeGameConfigSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.local_path = root / "app_env.local.ps1"
        self.example_path = root / "app_env.example.ps1"
        self.local_path.write_text(
            "\n".join(
                [
                    '$env:APP_PORT = "5001"',
                    '$env:WEGAME_GATEWAY_URL = "http://127.0.0.1:5010"',
                    '$env:WEGAME_GATEWAY_TOKEN = "fixture-secret-token"',
                    '$env:WEGAME_GATEWAY_TIMEOUT = "30"',
                    '$env:WEGAME_FALLBACK_TIMEOUT = "12"',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.example_path.write_text('$env:APP_PORT = "5001"\n', encoding="utf-8")
        self.path_patches = [
            patch.object(management, "APP_ENV_PATH", self.local_path),
            patch.object(management, "APP_ENV_EXAMPLE_PATH", self.example_path),
        ]
        for item in self.path_patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.path_patches):
            item.stop()
        self.temp_dir.cleanup()

    def test_webui_fields_mask_token_and_report_effective_status(self):
        with patch.dict(os.environ, {}, clear=True):
            result = config_facade.read_main_config()
            saved = config_facade.update_main_config({"APP_PORT": "5002"})
        fields = {item["key"]: item for item in result["fields"]}
        self.assertEqual(fields["WEGAME_GATEWAY_URL"]["value"], "http://127.0.0.1:5010")
        self.assertEqual(fields["WEGAME_GATEWAY_TOKEN"]["value"], "")
        self.assertTrue(fields["WEGAME_GATEWAY_TOKEN"]["configured"])
        self.assertEqual(result["wegame_config_status"], {
            "enabled": True,
            "url": "http://127.0.0.1:5010",
            "url_state": "configured",
            "source": "local_file",
            "token_configured": True,
            "gateway_timeout": 30,
            "fallback_timeout": 12,
            "ready": True,
            "read_only": True,
        })
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["config"]["wegame_config_status"], result["wegame_config_status"])
        self.assertNotIn("fixture-secret-token", json.dumps(result, ensure_ascii=False))
        self.assertNotIn("fixture-secret-token", json.dumps(saved, ensure_ascii=False))
        self.assertIn('$env:WEGAME_GATEWAY_TOKEN = "fixture-secret-token"', self.local_path.read_text(encoding="utf-8"))

    def test_invalid_url_is_not_echoed_in_status(self):
        self.local_path.write_text(
            '$env:WEGAME_GATEWAY_URL = "http://user:private@127.0.0.1:5010/?token=hidden"\n',
            encoding="utf-8",
        )
        with patch.dict(os.environ, {}, clear=True):
            result = config_facade.read_main_config()
        status = result["wegame_config_status"]
        self.assertEqual(status["url_state"], "invalid")
        self.assertFalse(status["enabled"])
        self.assertNotIn("private", json.dumps(status, ensure_ascii=False))
        self.assertNotIn("hidden", json.dumps(status, ensure_ascii=False))


class WeGameAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_primary_success_does_not_touch_gateway(self):
        gateway = FakeGateway()
        hybrid = HybridSo1Client(OkPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        raw = await hybrid.query_summoner("Fixture#12345", "HN1")
        self.assertIn(LEGACY_BASIC_URL, raw)
        self.assertEqual(gateway.cross_raw_calls, [])

    async def test_primary_failure_returns_marked_legacy_payload(self):
        gateway = FakeGateway()
        hybrid = HybridSo1Client(FailingPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        raw = await hybrid.query_summoner("Fixture#12345", "HN1")
        self.assertEqual(gateway.cross_raw_calls, [("Fixture#12345", "HN1", True)])
        self.assertTrue(raw[LEGACY_BASIC_URL]["success"])
        self.assertEqual(raw[LEGACY_BASIC_URL]["data"][WEGAME_PROVIDER_FIELD], WEGAME_PROVIDER_VALUE)
        self.assertEqual(raw[LEGACY_HISTORY_URL]["data"], [])
        self.assertEqual(raw[LEGACY_RANKED_URL]["data"], {"queues": []})

    async def test_unusable_primary_payload_triggers_fallback(self):
        gateway = FakeGateway()
        hybrid = HybridSo1Client(UnusablePayloadPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        raw = await hybrid.query_summoner("Fixture#12345", "HN1")
        self.assertEqual(len(gateway.cross_raw_calls), 1)
        self.assertEqual(raw[LEGACY_BASIC_URL]["data"][WEGAME_PROVIDER_FIELD], WEGAME_PROVIDER_VALUE)

    async def test_recoverable_partial_history_stays_on_primary(self):
        class PartialPrimary:
            async def query_summoner(self, summoner_name, region_name=None):
                raw = legacy_raw()
                raw[LEGACY_HISTORY_URL] = {"success": False, "recoverable_history_failure": True}
                return raw

        gateway = FakeGateway()
        hybrid = HybridSo1Client(PartialPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        raw = await hybrid.query_summoner("Fixture#12345", "HN1")
        self.assertEqual(gateway.cross_raw_calls, [])
        self.assertTrue(raw[LEGACY_HISTORY_URL]["recoverable_history_failure"])

    async def test_gateway_privacy_error_becomes_so1_error_without_leaking_identity(self):
        gateway = FakeGateway(error=WeGameGatewayError(403, "wegame_player_private", "private message"))
        hybrid = HybridSo1Client(FailingPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        with self.assertRaises(So1ClientError) as error:
            await hybrid.query_summoner("Fixture#12345", "HN1")
        text = str(error.exception)
        self.assertIn("status=403", text)
        self.assertIn("kind=wegame_player_private", text)
        self.assertNotIn("Fixture#12345", text)
        self.assertNotIn("private message", text)

    async def test_fallback_timeout_is_bounded(self):
        class SlowGateway(FakeGateway):
            def cross_raw(self, name, region=None, details=True):
                time.sleep(0.3)
                return super().cross_raw(name, region, details)

        hybrid = HybridSo1Client(FailingPrimary(), WeGameSo1Adapter(SlowGateway()), fallback_timeout=0.05)
        started = time.perf_counter()
        with self.assertRaises(So1ClientError):
            await hybrid.query_summoner("Fixture#12345", "HN1")
        self.assertLess(time.perf_counter() - started, 0.25)

    async def test_cancellation_is_not_swallowed(self):
        class CancelledPrimary:
            async def query_summoner(self, summoner_name, region_name=None):
                raise asyncio.CancelledError()

        gateway = FakeGateway()
        hybrid = HybridSo1Client(CancelledPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        with self.assertRaises(asyncio.CancelledError):
            await hybrid.query_summoner("Fixture#12345", "HN1")
        self.assertEqual(gateway.cross_raw_calls, [])

    async def test_profile_falls_back_when_primary_profile_or_battle_query_fails(self):
        for primary in (FailingProfilePrimary(), FailingPrimary()):
            with self.subTest(primary=type(primary).__name__):
                gateway = FakeGateway()
                hybrid = HybridSo1Client(primary, WeGameSo1Adapter(gateway), fallback_timeout=5)
                basic = await hybrid.query_profile("Fixture#12345", "HN1")
                self.assertEqual(basic[WEGAME_PROVIDER_FIELD], WEGAME_PROVIDER_VALUE)
                self.assertEqual(gateway.basic_calls, [("Fixture#12345", "HN1")])

    async def test_profile_uses_primary_result_when_available(self):
        gateway = FakeGateway()
        hybrid = HybridSo1Client(OkPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        basic = await hybrid.query_profile("Fixture#12345", "HN1")
        self.assertEqual(basic["puuid"], "target")
        self.assertNotIn(WEGAME_PROVIDER_FIELD, basic)
        self.assertEqual(gateway.basic_calls, [])

    def test_wrapper_is_noop_without_url(self):
        primary = OkPrimary()
        self.assertIs(wrap_so1_with_wegame_fallback(primary), primary)
        wrapped = wrap_so1_with_wegame_fallback(
            primary,
            gateway_url="http://127.0.0.1:5010",
            gateway_token="fixture-token",
            gateway_timeout=30,
            fallback_timeout=12,
        )
        self.assertIsInstance(wrapped, HybridSo1Client)


class WeGameBattleIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _context(self, client):
        return SimpleNamespace(
            so1_client=client,
            cross_cache=TTLCache(ttl_seconds=300),
            logger=Mock(),
            config=SimpleNamespace(cache_seconds=300),
            ensure_db=Mock(return_value=None),
        )

    async def test_query_cross_uses_gateway_fallback_and_skips_snapshot(self):
        payload = gateway_payload(history=[game(1, fields={"puuid": "target"})])
        gateway = FakeGateway(payload=payload)
        hybrid = HybridSo1Client(FailingPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        ctx = self._context(hybrid)
        with patch("services.cross_formatter.get_static_lol_data", return_value={}):
            pretty = await query_cross(ctx, name="Fixture#12345", region="HN1", output_format="pretty")
            raw = await query_cross(ctx, name="Fixture#12345", region="HN1", output_format="raw")
        self.assertTrue(pretty["identity_verified"])
        self.assertTrue(pretty["history_available"])
        self.assertEqual(pretty["battle_v2"]["summary"]["count"], 1)
        self.assertEqual(len(gateway.cross_raw_calls), 2)
        self.assertEqual(_state(ctx).writes, set())
        ctx.ensure_db.assert_not_called()
        self.assertNotIn("_resolved_provider", raw["basic"])
        self.assertNotIn(WEGAME_PROVIDER_FIELD, pretty)

    async def test_query_cross_time_uses_profile_fallback(self):
        basic = legacy_basic(lastGameDate=1780000000000)
        gateway = FakeGateway(payload=gateway_payload(basic=basic))
        hybrid = HybridSo1Client(FailingProfilePrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        ctx = self._context(hybrid)
        data = await query_cross_time(ctx, name="Fixture#12345", region="HN1")
        self.assertTrue(data["identity_verified"])
        self.assertEqual(data["last_game_time_ms"], 1780000000000)
        self.assertEqual(gateway.basic_calls, [("Fixture#12345", "HN1")])

    async def test_both_providers_failing_preserves_battle_unavailable_error(self):
        gateway = FakeGateway(error=WeGameGatewayError(0, "transport", "connect timeout"))
        hybrid = HybridSo1Client(FailingPrimary(), WeGameSo1Adapter(gateway), fallback_timeout=5)
        ctx = self._context(hybrid)
        with self.assertRaisesRegex(RuntimeError, "战绩查询暂不可用"):
            await query_cross(ctx, name="Fixture#12345", region="HN1", output_format="pretty")
        self.assertEqual(len(_state(ctx).data), 0)
        ctx.ensure_db.assert_not_called()


if __name__ == "__main__":
    unittest.main()
