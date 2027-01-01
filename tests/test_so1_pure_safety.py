"""Offline safety regression tests for the unreleased HTTP transport."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import requests

from routers.health import _so1_dependency
from so1_client import So1ClientError, So1TransientError
from so1_pure_client import So1PureClient


class PureSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "SO1_ACCOUNTS": "fixture-a:fixture-password;fixture-b:fixture-password",
            "SO1_MAX_CONCURRENT_PAGES": "2",
        })
        env.start()
        self.addCleanup(env.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = So1PureClient("fixture-a", "fixture-password")
        self.client._session_dir = directory.name

    def test_sessions_have_independent_cookies(self):
        with self.client._new_session() as source:
            source.cookies.set("session", "fixture", domain="example.invalid",
                               path="/", secure=True)
            snapshot = self.client._snapshot(source)
        with self.client._new_session(snapshot) as a, self.client._new_session(snapshot) as b:
            self.assertIsNot(a, b)
            self.assertIsNot(next(iter(a.cookies)), next(iter(b.cookies)))
            a.cookies.clear()
            self.assertEqual(b.cookies.get("session"), "fixture")
            self.assertEqual(snapshot[0].value, "fixture")

    def test_atomic_cookie_storage_and_distinct_names(self):
        acc = self.client._accounts[0]
        with self.client._new_session() as source:
            source.cookies.set("session", "fixture", domain="example.invalid",
                               path="/", secure=True, expires=2100000000)
            snapshot = self.client._snapshot(source)
        self.client._save_cookie(snapshot, acc)
        with self.client._new_session() as target:
            self.assertTrue(self.client._load_cookie(target, acc))
            cookie = next(iter(target.cookies))
            self.assertEqual(cookie.value, "fixture")
            self.assertTrue(cookie.secure)
            self.assertEqual(cookie.expires, 2100000000)
        self.assertNotEqual(self.client._cookie_file({"username": "a/b"}),
                            self.client._cookie_file({"username": "a_b"}))
        self.assertNotIn(acc["username"], Path(self.client._cookie_file(acc)).name)
        self.assertEqual(len(list(Path(self.client._session_dir).glob("*.tmp"))), 0)

    def test_strict_tls_and_no_redirects(self):
        session = MagicMock()
        response = session.post.return_value
        response.status_code = 302
        with self.assertRaises(So1ClientError):
            self.client._post_sync(session, "/fixture", {}, sign=False)
        self.assertIs(session.post.call_args.kwargs["verify"], True)
        self.assertIs(session.post.call_args.kwargs["allow_redirects"], False)

    def test_only_unambiguous_gateway_failure_is_transient(self):
        session = MagicMock()
        response = session.post.return_value
        response.status_code = 503
        response.json.side_effect = ValueError("not JSON")
        with self.assertRaises(So1TransientError):
            self.client._post_sync(session, "/fixture", {}, sign=False)
        response.json.side_effect = None
        response.json.return_value = {"errCode": "ERR_FORBIDDEN"}
        for status in (403, 429, 503):
            response.status_code = status
            with self.assertRaises(So1ClientError) as caught:
                self.client._post_sync(session, "/fixture", {}, sign=False)
            self.assertNotIsInstance(caught.exception, So1TransientError)

    async def test_probe_reports_verified_authentication_and_is_cached(self):
        expected = {"browser_up": True, "session_authenticated": True,
                    "reason": "authenticated"}
        with patch.object(self.client, "_probe_sync", return_value=expected) as probe, \
                patch.object(self.client, "_ensure_login", new_callable=AsyncMock) as login:
            first, second = await asyncio.gather(
                self.client.check_readiness(), self.client.check_readiness())
            self.assertEqual(first, expected)
            self.assertEqual(second, expected)
            probe.assert_called_once()
            login.assert_not_awaited()
            dependency = await _so1_dependency(self.client)
            self.assertEqual(dependency["status"], "up")
            self.assertEqual(dependency["transport"], "pure")
            self.assertEqual(dependency["browser_status"], "up")
            self.assertEqual(dependency["max_concurrent_pages"], 2)

    async def test_probe_failure_is_not_reported_as_up(self):
        with patch.object(self.client, "_probe_sync",
                          side_effect=requests.exceptions.SSLError("fixture")), \
                patch.object(self.client, "_ensure_login", new_callable=AsyncMock) as login:
            result = await _so1_dependency(self.client)
            self.assertEqual(result["status"], "down")
            self.assertEqual(result["browser_status"], "down")
            self.assertFalse(result["session_authenticated"])
            login.assert_not_awaited()

    def test_probe_rejection_never_posts_credentials(self):
        session = MagicMock()
        session.__enter__.return_value = session
        session.cookies = requests.cookies.RequestsCookieJar()
        session.get.return_value.status_code = 429
        with patch.object(self.client, "_new_session", return_value=session):
            result = self.client._probe_sync(self.client._accounts[0], ())
        self.assertFalse(result["session_authenticated"])
        self.assertEqual(result["reason"], "upstream_rate_limited")
        session.get.assert_called_once()
        session.post.assert_not_called()
        self.assertIs(session.get.call_args.kwargs["verify"], True)
        self.assertEqual(session.get.call_args.kwargs["timeout"], (2, 2))

    async def test_startup_initializes_once_not_from_health(self):
        with patch.object(self.client, "_ensure_login", new_callable=AsyncMock) as login:
            await self.client.init_browser()
            login.assert_awaited_once_with(self.client._accounts[0])

    async def test_profile_uses_new_resolve_endpoint(self):
        responses = [
            {
                "resolved": True,
                "puuid": "fixture",
                "gameName": "Fixture",
                "tagLine": "12345",
                "riotId": "Fixture#12345",
                "recommendedServerId": "HN1",
                "candidates": [{
                    "serverId": "HN1", "serverName": "艾欧尼亚",
                    "level": 10, "profileIconId": 7,
                }],
            },
        ]
        with patch.object(self.client, "_ensure_login", new=AsyncMock(return_value=())), patch.object(
            self.client, "_post", new=AsyncMock(side_effect=responses)
        ) as post:
            result = await self.client.query_profile("Fixture#12345")
        self.assertEqual(result["_resolved_puuid"], "fixture")
        self.assertEqual(result["_resolved_server_id"], "HN1")
        self.assertEqual([call.args[1] for call in post.await_args_list],
                         ["/api/league/players/resolve"])
        self.assertEqual(post.await_args_list[0].args[2],
                         {"gameName": "Fixture", "tagLine": "12345"})

    async def test_query_rejection_does_not_rotate_to_another_account(self):
        with patch.object(self.client, "_query_with_account", new_callable=AsyncMock,
                          side_effect=So1ClientError("fixture rejection")) as query:
            with self.assertRaises(So1ClientError):
                await self.client.query_summoner("fixture#12345")
            query.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
