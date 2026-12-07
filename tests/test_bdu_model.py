import unittest
from services.cross_formatter import build_battle_v2, BattleIdentityError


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
