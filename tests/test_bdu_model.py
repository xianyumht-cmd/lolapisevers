import json
import unittest
from services.cross_formatter import build_battle_v2, build_cross_pretty, BattleIdentityError
from services.storage_governance import SNAPSHOT_MAX_BYTES
from so1_client import LEGACY_BASIC_URL, LEGACY_HISTORY_URL, So1Client


def game(index, queue=2400, win=True, fields=None):
    target = {"puuid": "self", "teamId": 100, "championID": 157,
              "championName": "Yasuo", "kills": 5, "deaths": 2, "assists": 5,
              "win": win, "totalDamageDealtToChampions": 10000, **(fields or {})}
    others = [{"puuid": f"other-{i}", "riotIdGameName": "secret",
               "championName": "Hero", "teamId": 100, "kills": 5,
               "totalDamageDealtToChampions": 10000} for i in range(4)]
    return {"gameId": index, "platformId": "HN1", "queueId": queue,
            "gameCreation": 1780000000000 + index * 1000,
            "participants": [target, *others]}


class BattleModelTests(unittest.TestCase):
    def test_fifteen_rows_correct_scope_and_anonymous_peers(self):
        history = [game(i, win=i % 2 == 0) for i in range(15)]
        model = build_battle_v2({"puuid": "self"}, {}, history, {})
        self.assertEqual(model["summary"]["count"], 15)
        self.assertEqual(model["summary"]["wins"], 8)
        self.assertEqual(model["rows"][0]["match_id"], "14")
        self.assertEqual(model["rows"][0]["kp"], 40)
        self.assertEqual(model["rows"][0]["damage_share"], 20)
        self.assertIsNone(model["rows"][0]["vision"])
        self.assertNotIn("secret", str(model))
        self.assertNotIn("other-0", str(model))

    def test_archive_shaped_participants_survive_adapter_and_are_minimized_by_normalization(self):
        client = So1Client.__new__(So1Client)
        history = [game(i, queue=2400 if i <= 12 else 440) for i in range(1, 16)]
        for match in history:
            match["participants"] += [
                {"puuid": f"fixture-opponent-{i}", "championName": "FixtureHero", "teamId": 200}
                for i in range(5)
            ]
            for i, participant in enumerate(match["participants"]):
                # Duplicates are valid display values. The target uses the
                # same stable upstream identifier throughout the history.
                participant.update(riotIdGameName="虚构玩家・Étoile", riotIdTagline="例42",
                                   participantId=i + 1, playerSubteamId=0)
        responses = {
            "server_info": {"errCode": "0", "data": {"puuid": "self", "serverId": "HN1"}},
            "overview": {"errCode": "0", "data": {"base": {
                "puuid": "self", "gameName": "虚构玩家・Étoile", "tagLine": "例42",
            }, "ranked": {"queues": {}}}},
            "match_analysis": {"errCode": "0", "data": {
                "matchHistory": history, "statistics": {}, "relationship": [],
            }},
        }
        mapped = client._build_legacy_payload({
            endpoint: client._unwrap_new_response(response) for endpoint, response in responses.items()
        })
        legacy = mapped[LEGACY_HISTORY_URL]["data"]
        self.assertEqual(legacy, history)
        self.assertEqual(len(legacy), 15)
        for field in ("riotIdGameName", "riotIdTagline"):
            self.assertEqual(sum(isinstance(p[field], str) and bool(p[field])
                                 for game in legacy for p in game["participants"]), 150)
        basic = mapped[LEGACY_BASIC_URL]["data"]
        image_ids = {}
        pretty = build_cross_pretty("虚构玩家・Étoile#例42", "", basic, {}, legacy, [],
                                    match_riot_ids=image_ids)
        self.assertEqual(pretty["name"], "虚构玩家・Étoile#例42")
        rows = pretty["battle_v2"]["rows"]
        self.assertEqual(len(rows), 15)
        for row in rows:
            roster = row["participants"]
            self.assertEqual([p["team"] for p in roster], [100] * 5 + [200] * 5)
            self.assertEqual([p["target"] for p in roster], [True] + [False] * 9)
            self.assertEqual(image_ids[row["platform_id"], row["match_id"]],
                             ("",) + ("虚构玩家・Étoile#例42",) * 9)
        serialized = json.dumps(pretty, ensure_ascii=False)
        for internal in ("riotIdGameName", "riotIdTagline", "puuid", "fixture-opponent", "participantId"):
            self.assertNotIn(internal, serialized)

    def test_unknown_is_not_false_or_zero_and_arena_is_not_binary(self):
        history = [game(1, win="false", fields={"kills": None}),
                   game(2, queue=1700, win=True, fields={"subteamPlacement": 2})]
        model = build_battle_v2({"puuid": "self"}, {}, history, {})
        self.assertEqual(model["summary"]["unknown"], 2)
        self.assertIsNone(model["summary"]["winrate"])
        self.assertIsNone(model["rows"][1]["kda"])
        self.assertEqual(model["rows"][0]["placement"], 2)
        self.assertIsNone(model["rows"][0]["kp"])

    def test_duplicate_identity_rejected(self):
        with self.assertRaises(BattleIdentityError):
            build_battle_v2({"puuid": "self"}, {}, [game(1), game(1)], {})


    def test_large_arena_projection_fits_existing_snapshot_budget(self):
        history = []
        for i in range(15):
            item = game(i + 1, queue=1700, fields={"subteamPlacement": 1})
            item["participants"] += [
                {"puuid": f"fixture-{j}", "riotIdGameName": "not-retained",
                 "championName": "FixtureHero", "teamId": 200, "playerSubteamId": j // 2,
                 "kills": 999, "deaths": 999, "assists": 999,
                 "totalDamageDealtToChampions": 999999, "totalDamageTaken": 999999,
                 "goldEarned": 999999}
                for j in range(5, 24)
            ]
            history.append(item)
        basic = {"puuid": "self", "_resolved_puuid": "self", "_resolved_server_id": "HN1",
                 "gameName": "Fixture", "tagLine": "12345", "privacy": "PUBLIC"}
        pretty = build_cross_pretty("Fixture#12345", "", basic, {}, history, [])
        raw_bytes = json.dumps(pretty, ensure_ascii=False).encode("utf-8")
        self.assertLess(len(raw_bytes), SNAPSHOT_MAX_BYTES)
        self.assertNotIn("not-retained", raw_bytes.decode("utf-8"))
        print(f"BDU synthetic 15 x 24 participant snapshot: {len(raw_bytes)} bytes")
