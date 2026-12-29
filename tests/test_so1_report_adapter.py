"""Offline regression tests for the 2026-12-29 SO1 /api/* migration."""

import os
import unittest
from unittest.mock import AsyncMock, patch

from services.cross_formatter import build_cross_pretty, validate_battle_identity
from services.cross_query_service import consume_cross_raw
from so1_client import (
    LEGACY_BASIC_URL,
    LEGACY_HISTORY_URL,
    So1ClientError,
    build_legacy_payload_from_report,
)
from so1_pure_client import So1PureClient


def legacy_report():
    profile = {
        "puuid": "self-puuid", "serverId": "HN1", "serverName": "艾欧尼亚",
        "gameName": "Fixture", "tagLine": "12345", "riotId": "Fixture#12345",
        "profileIconId": 7, "level": 30, "privacy": "PUBLIC",
        "lastGameAt": "2026-12-28T00:00:00.000Z",
    }
    resolve = {
        "resolved": True, "puuid": "self-puuid", "gameName": "Fixture",
        "tagLine": "12345", "riotId": "Fixture#12345",
        "recommendedServerId": "HN1",
        "candidates": [{"serverId": "HN1", "serverName": "艾欧尼亚", "level": 30,
                        "profileIconId": 7, "lastGameAt": "2026-12-29T11:00:00.000Z"}],
    }
    match = {
        "gameId": 900000000001, "serverId": "HN1", "queueId": 420,
        "gameMode": "CLASSIC", "playedAt": "2026-12-29T10:00:00.000Z",
        "gameDuration": 1800, "win": True,
        "self": {
            "puuid": "self-puuid", "teamId": 100, "championId": 157,
            "championName": "疾风剑豪", "championLevel": 16, "position": "MIDDLE",
            "items": [3006, 6672, 0, 0, 0, 0, 3340], "summonerSpells": [4, 14],
            "runes": {"primaryTreeId": 8000, "keystoneId": 8021,
                      "secondaryTreeId": 8400, "subPerkIds": [8444, 8242]},
            "kda": {"kills": 8, "deaths": 2, "assists": 6},
            "cs": {"minions": 200, "neutral": 4},
            "killParticipation": 61.4,
            "damage": {"toChampions": 25000, "share": 15.1},
            "gold": {"earned": 14000, "share": 18.3},
            "vision": {"score": 24},
        },
        "players": [
            {"puuid": "self-puuid", "teamId": 100, "gameName": "Fixture", "tagLine": "12345",
             "championId": 157, "championName": "疾风剑豪", "position": "MIDDLE", "isSelf": True},
            *[
                {"puuid": f"peer-{i}", "teamId": 100 if i < 5 else 200,
                 "gameName": f"Peer{i}", "tagLine": str(10000 + i),
                 "championId": 1 + i, "championName": f"英雄{i}", "position": "TOP",
                 "isSelf": False}
                for i in range(9)
            ],
        ],
    }
    report = {
        "profile": profile,
        "ranked": {
            "solo": {"queue": "solo", "tier": "EMERALD", "division": "II", "lp": 71,
                     "wins": 20, "losses": 10, "previousTier": "PLATINUM"},
            "flex": None, "highestTier": "EMERALD", "previousSeasonTier": "PLATINUM",
        },
        "matches": {"page": 1, "pageSize": 20, "items": [match], "hasMore": False},
    }
    return report, resolve, resolve["candidates"][0]


class So1ReportAdapterTests(unittest.TestCase):
    def test_new_report_maps_into_existing_battle_models(self):
        report, resolve, candidate = legacy_report()
        raw = build_legacy_payload_from_report(report, resolve, candidate)
        self.assertTrue(raw[LEGACY_BASIC_URL]["success"])
        self.assertEqual(raw[LEGACY_BASIC_URL]["data"]["_resolved_server_id"], "HN1")
        self.assertEqual(raw[LEGACY_BASIC_URL]["data"]["lastGameDate"],
                         1798538400000)  # 2026-12-29T10:00:00Z from the newest match
        history = raw[LEGACY_HISTORY_URL]["data"]
        self.assertEqual(len(history), 1)
        self.assertEqual(len(history[0]["participants"]), 10)
        parsed = consume_cross_raw(raw)
        basic = validate_battle_identity("Fixture#12345", "", parsed["basic"])
        pretty = build_cross_pretty("Fixture#12345", "", basic, parsed["rank"],
                                    parsed["history"], parsed["errors"])
        self.assertEqual(pretty["rank"], "单双排 流光翡翠 II 71LP")
        row = pretty["battle_v2"]["rows"][0]
        self.assertEqual(row["match_id"], "900000000001")
        self.assertEqual((row["kills"], row["deaths"], row["assists"]), (8, 2, 6))
        self.assertTrue(row["win"])
        self.assertEqual(row["kp"], 61.4)
        self.assertEqual(row["damage_share"], 15.1)
        self.assertEqual(row["gold_share"], 18.3)
        self.assertEqual(len(row["participants"]), 10)
        self.assertTrue(row["participants"][0]["target"])


class So1AccountFailoverTests(unittest.IsolatedAsyncioTestCase):
    async def test_membership_expired_account_switches_to_next_account(self):
        with patch.dict(os.environ, {
            "SO1_ACCOUNTS": "expired:fixture;member:fixture",
            "SO1_MAX_CONCURRENT_PAGES": "2",
        }):
            client = So1PureClient("expired", "fixture")
        query = AsyncMock(side_effect=[
            So1ClientError("so1 HTTP 403 (membership_expired)", code="membership_expired",
                           status_code=403),
            {"fixture": "ok"},
        ])
        with patch.object(client, "_query_with_account", query):
            result = await client.query_summoner("Fixture#12345")
        self.assertEqual(result, {"fixture": "ok"})
        self.assertEqual(query.await_count, 2)
        self.assertIn("expired", client._account_cooldown_until)

    async def test_global_upstream_rejection_does_not_rotate_accounts(self):
        with patch.dict(os.environ, {
            "SO1_ACCOUNTS": "first:fixture;second:fixture",
            "SO1_MAX_CONCURRENT_PAGES": "2",
        }):
            client = So1PureClient("first", "fixture")
        query = AsyncMock(side_effect=So1ClientError(
            "so1 HTTP 502 (league_invalid_result)", code="league_invalid_result",
            status_code=502))
        with patch.object(client, "_query_with_account", query):
            with self.assertRaises(So1ClientError):
                await client.query_summoner("Fixture#12345")
        self.assertEqual(query.await_count, 1)


if __name__ == "__main__":
    unittest.main()
