import unittest
from services.battle_delivery import (
    BattleQueryIntent, create_battle_context, resolve_battle_context,
    select_battle_view, format_battle_view_text,
)
from services.cross_formatter import build_battle_v2
from tests.test_bdu_model import game


class BattleViewTests(unittest.TestCase):
    def setUp(self):
        self.model = build_battle_v2({"puuid": "self"}, {}, [game(i) for i in range(1, 16)], {})
        self.payload = {"battle_v2": self.model, "name": "Fixture#12345", "source": "live"}
        self.name = "Fixture#12345"

    def test_all_view_projections(self):
        for view in ("overview", "list", "ranked", "champions", "performance", "modes"):
            with self.subTest(view=view):
                data = select_battle_view(self.payload, BattleQueryIntent(view=view), name=self.name)
                self.assertEqual(data["view_summary"]["count"], 15)
                text = format_battle_view_text(data)
                self.assertIn(self.name, text)
                self.assertNotIn("secret", text)
                if view == "overview":
                    self.assertIn("最近一场", text)
                    self.assertNotIn("#02", text)
                if view == "list":
                    self.assertIn("#15", text)
                if view == "champions":
                    self.assertEqual(data["view_champions"][0]["count"], 15)

    def test_mode_filter_and_stable_index(self):
        intent = BattleQueryIntent(view="list", mode="hextech")
        data = select_battle_view(self.payload, intent, name=self.name)
        token = data["battle_context"]
        key = resolve_battle_context(token, self.name, "", "hextech", 3)
        self.assertEqual(key, ("HN1", "13"))
        with self.assertRaises(ValueError):
            resolve_battle_context(token, "Other#12345", "", "hextech", 3)
        with self.assertRaises(ValueError):
            resolve_battle_context(token, self.name, "", "solo", 3)
        new = build_battle_v2({"puuid": "self"}, {}, [game(i) for i in range(2, 17)], {})
        match = select_battle_view({"battle_v2": new}, BattleQueryIntent(view="match", mode="hextech", match_index=3),
                                   name=self.name, match_key=key)
        self.assertEqual(match["view_match"]["match_id"], "13")


    def test_overview_png_budget_and_no_network(self):
        import io
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from PIL import Image
        from renderers.cross_image import build_bdu_image_response
        data = select_battle_view(self.payload, BattleQueryIntent(), name=self.name)
        with patch("renderers.cross_image.prefetch_image_urls", side_effect=AssertionError("remote assets")), patch(
            "requests.get", side_effect=AssertionError("network")
        ):
            start = time.perf_counter()
            response = build_bdu_image_response(SimpleNamespace(), data, format_battle_view_text(data))
            elapsed = (time.perf_counter() - start) * 1000
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, "image/png")
        self.assertLessEqual(len(response.body), 100 * 1024)
        with Image.open(io.BytesIO(response.body)) as img:
            self.assertGreaterEqual(img.width, 360)
            self.assertGreaterEqual(img.height, 420)
        print(f"BDU synthetic overview: {len(response.body)} bytes, {elapsed:.1f} ms")


    def test_partial_overview_does_not_claim_empty_history(self):
        data = select_battle_view({**self.payload, "battle_v2": build_battle_v2({"puuid": "self"}, {}, [], {}),
                                  "history_available": False}, BattleQueryIntent(), name=self.name)
        self.assertIn("近期详细战绩暂不可用", format_battle_view_text(data))
        with self.assertRaises(ValueError):
            select_battle_view({**data, "history_available": False}, BattleQueryIntent(view="list"), name=self.name)
