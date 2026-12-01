import asyncio
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from services.api_parser_center import ProviderExecution

from cache import TTLCache
from services.lolban_service import (
    LolBanProvider,
    LolBanService,
    clean_payload,
    create_lolban_service,
)


def payload(qq: str, status: str = "正常"):
    return {
        "code": 200,
        "by": "test",
        "msg": "此账号状态正常" if status == "正常" else "此账号已被封禁",
        "data": {
            "qq": qq,
            "ban_time": "",
            "end_time": "账号状态正常" if status == "正常" else "1天",
            "status": status,
        },
    }


class FakeProvider:
    def __init__(self, name, *, result=None, error=None, delay=0):
        self.name = name
        self.result = result
        self.error = error
        self.delay = delay
        self.calls = 0
        self.lock = threading.Lock()

    def query(self, qq):
        with self.lock:
            self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result or payload(qq)


class LolBanServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_fallback_and_fresh_cache(self):
        failed = FakeProvider("primary", error=TimeoutError("secret-token-in-url"))
        success = FakeProvider("backup")
        service = LolBanService([failed, success], snapshot_store=None)

        live, source, ttl = await service.get_result("2621735529")

        self.assertEqual(source, "live")
        self.assertEqual(ttl, service.normal_cache_seconds)
        self.assertEqual(live["provider"], "backup")
        self.assertEqual(live["fallback_reason"], "provider_fallback")
        self.assertEqual(
            [item["provider"] for item in live["attempts"]],
            ["primary", "backup"],
        )
        self.assertNotIn("secret-token-in-url", str(live["attempts"]))

        cached, source, _ = await service.get_result("2621735529")
        self.assertEqual(source, "cache")
        self.assertEqual(failed.calls, 1)
        self.assertEqual(success.calls, 1)

        live["data"]["status"] = "tampered"
        self.assertEqual(cached["data"]["status"], "正常")

    async def test_banned_result_uses_longer_cache(self):
        provider = FakeProvider(
            "primary",
            result=payload("2621735529", "封禁"),
        )
        service = LolBanService(
            [provider],
            normal_cache_seconds=10,
            banned_cache_seconds=60,
            snapshot_store=None,
        )

        result, source, ttl = await service.get_result("2621735529")

        self.assertEqual(source, "live")
        self.assertEqual(result["data"]["status"], "封禁")
        self.assertEqual(ttl, 60)

    async def test_stale_result_is_used_only_after_all_providers_fail(self):
        provider = FakeProvider("primary")
        service = LolBanService(
            [provider],
            stale_cache_seconds=3600,
            snapshot_store=None,
        )
        await service.get_result("2621735529")

        service._normal_cache = TTLCache(ttl_seconds=60)
        service._banned_cache = TTLCache(ttl_seconds=60)
        provider.error = ConnectionError("provider offline")

        stale, source, ttl = await service.get_result("2621735529")

        self.assertEqual(source, "stale")
        self.assertEqual(ttl, 0)
        self.assertEqual(stale["fallback_reason"], "all_providers_failed")
        self.assertEqual(stale["stale_origin"], "memory")
        self.assertEqual(stale["data"]["status"], "正常")

    async def test_concurrent_cache_miss_is_singleflight_per_qq(self):
        provider = FakeProvider("primary", delay=0.05)
        service = LolBanService([provider], snapshot_store=None)

        results = await asyncio.gather(
            service.get_result("2621735529"),
            service.get_result("2621735529"),
            service.get_result("2621735529"),
        )

        self.assertEqual(provider.calls, 1)
        self.assertEqual({item[1] for item in results}, {"live", "cache"})

    async def test_no_provider_has_sanitized_failure(self):
        service = LolBanService([], snapshot_store=None)

        with self.assertRaisesRegex(RuntimeError, "providers_not_configured"):
            await service.get_result("2621735529")

        health = service.health()
        self.assertFalse(health["configured"])
        self.assertEqual(health["provider_count"], 0)
        self.assertEqual(
            health["last_error_class"],
            "providers_not_configured",
        )
        self.assertFalse(health["persistent_snapshot_enabled"])

    async def test_stale_store_is_bounded(self):
        provider = FakeProvider("primary")
        service = LolBanService(
            [provider],
            max_stale_entries=2,
            snapshot_store=None,
        )

        await service.get_result("10001")
        await service.get_result("10002")
        await service.get_result("10003")

        self.assertEqual(service.health()["stale_cache_entries"], 2)
        self.assertEqual(len(service._query_locks), 64)

    def test_upstream_cannot_substitute_a_different_qq(self):
        wrong_account = payload("10002")

        with self.assertRaisesRegex(RuntimeError, "qq mismatch"):
            clean_payload("10001", wrong_account)

    def test_invalid_optional_provider_config_degrades_initial_factory(self):
        with patch.dict(
            os.environ,
            {"LOL_BAN_PROVIDERS_JSON": "{"},
            clear=False,
        ):
            service = create_lolban_service()

        health = service.health()
        self.assertFalse(health["configured"])
        self.assertEqual(
            health["configuration_error_code"],
            "invalid_provider_configuration",
        )
        self.assertEqual(
            health["configuration_error_class"],
            "RuntimeError",
        )

    def test_strict_factory_rejects_invalid_provider_config(self):
        with patch.dict(
            os.environ,
            {"LOL_BAN_PROVIDERS_JSON": "{"},
            clear=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
                create_lolban_service(strict_configuration=True)

    def test_provider_timeout_is_read_from_current_environment(self):
        provider_json = json.dumps(
            [
                {
                    "id": "runtime-timeout",
                    "url": "https://example.test/query",
                    "method": "GET",
                }
            ]
        )
        environment = {
            "LOL_BAN_PROVIDERS_JSON": provider_json,
            "LOL_BAN_UPSTREAM_URL": "",
            "LOL_BAN_TIMEOUT": "17.5",
            "LOL_BAN_SNAPSHOT_ENABLED": "0",
        }
        with patch.dict(os.environ, environment, clear=False), patch(
            "services.lolban_service.enabled_providers",
            return_value=[],
        ):
            service = create_lolban_service(strict_configuration=True)

        self.assertEqual(len(service.providers), 1)
        self.assertEqual(service.providers[0].timeout_seconds, 17.5)


    def test_post_json_provider_uses_only_json_request_body(self):
        provider = LolBanProvider(
            name="json-provider",
            url="https://example.test/api/league/ban-check",
            method="POST",
            json_body={"qq": "$qq"},
        )
        captured = {}

        def capture_request(prepared):
            captured.update(prepared.requests_kwargs())
            result = payload("97077000")
            return ProviderExecution(
                status_code=200,
                elapsed_ms=0,
                content_type="application/json",
                payload=result,
                text=json.dumps(result),
            )

        with patch(
            "services.lolban_service.execute_request",
            side_effect=capture_request,
        ):
            provider.query("97077000")

        self.assertEqual(captured["json"], {"qq": "97077000"})
        self.assertNotIn("data", captured)
        self.assertEqual(
            {key for key in ("json", "data") if key in captured},
            {"json"},
        )

    def test_post_form_provider_still_injects_qq_into_form(self):
        provider = LolBanProvider(
            name="form-provider",
            url="https://example.test/query",
            method="POST",
            form={"action": "query_lol"},
        )
        captured = {}

        def capture_request(prepared):
            captured.update(prepared.requests_kwargs())
            result = payload("97077000")
            return ProviderExecution(
                status_code=200,
                elapsed_ms=0,
                content_type="application/json",
                payload=result,
                text=json.dumps(result),
            )

        with patch(
            "services.lolban_service.execute_request",
            side_effect=capture_request,
        ):
            provider.query("97077000")

        self.assertEqual(
            captured["data"],
            {"action": "query_lol", "qq": "97077000"},
        )
        self.assertNotIn("json", captured)

    def test_get_provider_still_injects_qq_into_query(self):
        provider = LolBanProvider(
            name="get-provider",
            url="https://example.test/query",
            method="GET",
            query_params={"token": "test-token"},
        )
        captured = {}

        def capture_request(prepared):
            captured.update(prepared.requests_kwargs())
            result = payload("97077000")
            return ProviderExecution(
                status_code=200,
                elapsed_ms=0,
                content_type="application/json",
                payload=result,
                text=json.dumps(result),
            )

        with patch(
            "services.lolban_service.execute_request",
            side_effect=capture_request,
        ):
            provider.query("97077000")

        self.assertEqual(
            captured["params"],
            {"token": "test-token", "qq": "97077000"},
        )
        self.assertNotIn("data", captured)
        self.assertNotIn("json", captured)

    def test_post_json_provider_sends_json_body_to_local_stub(self):
        received = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                content_length = int(self.headers.get("Content-Length", "0"))
                received["body"] = self.rfile.read(content_length)
                received["content_type"] = self.headers.get("Content-Type", "")
                response_body = json.dumps(payload("97077000")).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                self.wfile.write(response_body)

            def log_message(self, _format, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            provider = LolBanProvider(
                name="json-stub-provider",
                url=(
                    f"http://127.0.0.1:{server.server_port}"
                    "/api/league/ban-check"
                ),
                method="POST",
                headers={"Content-Type": "application/json"},
                json_body={"qq": "$qq"},
            )
            result = provider.query("97077000")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

        request_body = received["body"].decode("utf-8")
        self.assertEqual(received["content_type"], "application/json")
        self.assertEqual(json.loads(request_body), {"qq": "97077000"})
        self.assertNotIn("qq=", request_body)
        self.assertEqual(result["data"]["qq"], "97077000")

if __name__ == "__main__":
    unittest.main()
