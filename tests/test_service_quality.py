from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from services import service_quality as q


class ServiceQualityTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        guard = patch.object(q, "disk_state", return_value={"state": "ok"})
        guard.start()
        self.addCleanup(guard.stop)

    def test_semantic_result_and_privacy(self):
        trace = q.Trace("battle", "a" * 40)
        token = q._current.set(trace)
        try:
            q.bind_request("battle", trace.event["request_id"], "qq-123456789")
            q.mark_result("battle", {"source": "cache", "cache_origin": "snapshot",
                "raw_ok": True, "history_available": True, "recent_matches": [], "name": "PRIVATE_PLAYER",
                "cookie": "PRIVATE_COOKIE", "is_stale": True})
            with q.span("parse"):
                pass
        finally:
            q._current.reset(token)
        event = trace.finish(200, True, 100, 120)
        self.assertEqual(event["outcome"], "degraded")
        self.assertEqual(event["origin"], "snapshot")
        self.assertEqual(event["client_request_id"], "")
        self.assertNotIn("PRIVATE", str(event))
        self.assertEqual(event["spans"][0]["stage"], "parse")

    def test_missing_history_is_not_an_empty_success(self):
        trace = q.Trace("battle", "a" * 40)
        token = q._current.set(trace)
        try:
            q.mark_result("battle", {"raw_ok": True, "recent_matches": [], "source": "live"})
            self.assertEqual(trace.event["outcome"], "unknown")
            q.mark_result("battle", {"raw_ok": True, "history_available": True, "recent_matches": []})
            self.assertEqual(trace.event["outcome"], "empty")
        finally:
            q._current.reset(token)

    def test_source_family_does_not_retain_suffix(self):
        self.assertEqual(q._source_family("opgg-aram-augments-PRIVATE"), "opgg-augments")
        self.assertEqual(q._source_family("risk_provider_PRIVATE"), "risk-provider")
        self.assertEqual(q._source_family("PRIVATE"), "other-upstream")

    def test_unknown_http_200_is_not_success(self):
        trace = q.Trace("battle", "b" * 40)
        self.assertEqual(trace.finish(200, True, 0, 1)["outcome"], "unknown")

    def test_bounded_queue_and_writer_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "quality.db"
            writer = q.QualityWriter(db, build="c" * 40, capacity=1)
            trace = q.Trace("lolban", "c" * 40)
            trace.update(outcome="success")
            event = trace.finish(200, True, 64, 100)
            writer.submit(event)
            writer.submit(event)
            self.assertEqual(writer.dropped, 1)
            writer.start()
            deadline = time.monotonic() + 3
            while writer.written < 1 and time.monotonic() < deadline:
                time.sleep(.02)
            writer.stop()
            self.assertEqual(writer.written, 1)
            summary = q.read_summary(path=db)
            self.assertEqual(summary["requests"]["n"], 1)
            self.assertEqual(summary["requests"]["p50"], 100)
            self.assertIsNone(summary["requests"]["p99"])
            self.assertEqual(summary["state"], "incomplete")
            self.assertEqual(q.read_trace(event["request_id"], path=db), event)

    def test_console_route_is_public_but_quality_data_requires_token(self):
        import os
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from lanzou_update_push_api_server.config import AppConfig
        from lanzou_update_push_api_server.server import create_app

        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"WEBUI_ADMIN_TOKEN": "quality-test-token"}):
            app = create_app(AppConfig(state_path=Path(directory) / "state.json",
                                       watchers=[], scan_on_start=False))
            with patch("lanzou_update_push_api_server.control_extensions.read_summary",
                       return_value={"state": "unavailable"}) as reader:
                client = TestClient(app)
                shell = client.get("/service-quality")
                self.assertEqual(shell.status_code, 200)
                self.assertIn("qualityTrend", shell.text)
                self.assertEqual(client.get("/admin/service-quality").status_code, 401)
                reader.assert_not_called()
                result = client.get("/admin/service-quality",
                                    headers={"x-admin-token": "quality-test-token"})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json(), {"state": "unavailable"})

    def test_no_database_read_does_not_create_file(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "missing.db"
            self.assertEqual(q.read_summary(path=db)["state"], "unavailable")
            self.assertFalse(db.exists())

    def test_http_status_and_unsent_response_override_business_success(self):
        for status, sent, expected in ((503, True, "failed"), (200, False, "failed"),
                                       (400, True, "invalid")):
            trace = q.Trace("battle", "unknown")
            trace.update(outcome="success")
            self.assertEqual(trace.finish(status, sent, 0, 5)["outcome"], expected)

    def test_telemetry_never_masks_business_result(self):
        @q.measured("upstream", http=True)
        def work():
            return SimpleNamespace(ok=True, status_code=200, attempts=10**1000)
        trace = q.Trace("battle", "a" * 40)
        token = q._current.set(trace)
        try:
            self.assertTrue(work().ok)
            q.mark_result("lolban", {"source": "live", "snapshot_age_seconds": 10**1000,
                                     "data": {"status": "正常"}})
            self.assertEqual(trace.event["outcome"], "success")
        finally:
            q._current.reset(token)

    def test_semaphore_cancellation_releases_waiter(self):
        async def run():
            semaphore = asyncio.Semaphore(0)
            async def wait():
                async with q.observed_slot(semaphore):
                    self.fail("unexpected permit")
            task = asyncio.create_task(wait())
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(q._so1["waiting"], 0)
            self.assertEqual(q._so1["inflight"], 0)
        asyncio.run(run())

    def test_middleware_uses_route_not_query_string(self):
        async def run():
            events = []
            async def app(scope, receive, send):
                q.mark_result("lolban", {"source": "live", "data": {"status": "正常"}})
                await send({"type": "http.response.start", "status": 200})
                await send({"type": "http.response.body", "body": b"secret"})
            async def send(_message):
                pass
            owner = SimpleNamespace(state=SimpleNamespace(
                quality_writer=SimpleNamespace(submit=events.append),
                build_info={"commit_sha": "d" * 40}))
            await q.QualityMiddleware(app)({"type": "http", "method": "GET", "path": "/lolban",
                "query_string": b"qq=123456789", "app": owner}, None, send)
            self.assertEqual(events[0]["outcome"], "success")
            self.assertEqual(events[0]["response_bytes"], 6)
            self.assertNotIn("123456789", str(events))
            self.assertNotIn("secret", str(events))
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
