import base64
import hashlib
import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw

from renderers import cross_image
from routers.groupguard_delivery import router
from services.battle_delivery import (
    BattleQueryIntent, battle_structured_result, format_battle_view_text, select_battle_view,
)
from tests.bdu_render_evidence import NAME, example_history, payloads, render_context
from tests.test_bdu_identity import context, profile, upstream


def render(ctx, payload, annotations=()):
    return cross_image.build_bdu_image_response(ctx, payload, format_battle_view_text(payload), annotations)


class BattleRenderingTests(unittest.TestCase):
    def test_all_views_stay_in_budget_offline(self):
        ctx = render_context()
        # A real cache with misses can queue the existing overview/list
        # refresh. Patch this seam to confirm it stays opt-in and nonblocking.
        ctx.image_asset_cache = Mock()
        ctx.image_asset_cache.get.return_value = None
        with patch("renderers.cross_image.build_query_text_card_response",
                   side_effect=AssertionError("dedicated render expected")) as generic, patch(
            "requests.get", side_effect=AssertionError("blocking network")
        ) as network, patch("renderers.cross_image.prefetch_image_urls") as prefetch:
            for case, payload, annotations in payloads():
                with self.subTest(case=case):
                    result = render(ctx, payload, annotations)
                    self.assertEqual(result.status_code, 200)
                    self.assertLessEqual(len(result.body), cross_image._BDU_IMAGE_BUDGETS[payload["view"]])
                    self.assertEqual(result.headers["Cache-Control"], "no-store")
                    with Image.open(io.BytesIO(result.body)) as image:
                        self.assertEqual(image.format, "PNG")
                        image.verify()
        generic.assert_not_called()
        network.assert_not_called()
        self.assertEqual([c.kwargs["max_assets"] for c in prefetch.call_args_list], [2, 72])
        self.assertTrue(all(c.kwargs["blocking_network"] is False for c in prefetch.call_args_list))

    def test_target_identity_teams_missing_fields_and_name_fallback(self):
        for case, payload, _annotations in payloads():
            if case not in {"match_arena", "match_hextech"}:
                continue
            with self.subTest(case=case):
                participants = payload["view_match"]["participants"]
                labels = []
                paint = cross_image._BattleCard.text

                def capture(card, x, y, label, **kwargs):
                    labels.append((x, str(label)))
                    return paint(card, x, y, label, **kwargs)

                payload = {
                    **payload, "view_match_player": "长" * 90 + "#Fixture",
                    "source": "snapshot", "is_stale": True, "snapshot_updated_at": "2026-12-06 12:30",
                }
                self.assertNotIn("peer-fixture-not-for-display", repr(battle_structured_result(payload)))
                self.assertNotIn("synthetic-peer", repr(battle_structured_result(payload)))
                with patch.object(cross_image._BattleCard, "text", capture):
                    self.assertEqual(render(render_context(), payload).status_code, 200)
                self.assertEqual([label for x, label in labels if x == 30 and label.startswith("队 ")],
                                 [f"队 {row['team']}" for row in participants])
                self.assertEqual(sum(x == 98 and label.startswith("目标 · ") for x, label in labels), 1)
                self.assertEqual([label for x, label in labels if x == 232 and "#" in label],
                                 ["长" * 90 + "#Fixture"])
                self.assertTrue(any("历史记录采集：2026-12-06" in label for _, label in labels))
                self.assertIn((30, "技能  闪现  /  标记"), labels)
                self.assertTrue(any(label == "未识别" for _, label in labels))
                self.assertTrue(any(label == "暂无" for _, label in labels))
                self.assertFalse(any("999998" in label for _, label in labels))
                self.assertEqual(len(participants), 24 if case == "match_arena" else 10)

    def test_match_identity_cells_follow_their_statistics_after_team_sort(self):
        for case, payload, _annotations in payloads():
            if payload["view"] != "match":
                continue
            with self.subTest(case=case):
                # Reverse the source order to exercise team and Arena subteam sorting.
                match = payload["view_match"]
                roster = list(reversed(match["participants"]))
                labels = tuple(reversed(payload["view_match_riot_ids"]))
                payload = {**payload, "view_match": {**match, "participants": roster},
                           "view_match_riot_ids": labels}
                actual = {}
                paint = ImageDraw.ImageDraw.text

                def capture(draw, xy, text, *args, **kwargs):
                    actual[xy] = text
                    return paint(draw, xy, text, *args, **kwargs)

                with patch.object(ImageDraw.ImageDraw, "text", capture):
                    self.assertEqual(render(render_context(), payload).status_code, 200)
                identity = payload["view_match_player"]
                expected = sorted(zip(roster, labels or ("",) * len(roster)),
                                  key=lambda entry: entry[0]["team"])
                self.assertEqual(len(expected), 24 if case == "match_arena" else 10)
                for index, (player, label) in enumerate(expected):
                    y = 419 + index * 30
                    target = player["target"]
                    self.assertEqual(actual[30, y], f"队 {player['team']}")
                    self.assertEqual(actual[98, y], ("目标 · " if target else "") + player["champion"])
                    self.assertEqual(actual[434, y], cross_image._bdu_kda(player))
                    expected_identity = identity if target else label
                    if not expected_identity:
                        self.assertNotIn((232, y), actual)
                    elif case == "match_long_id" and expected_identity.endswith("#青空42"):
                        self.assertTrue(actual[232, y].endswith("...#青空42"))
                    else:
                        self.assertEqual(actual[232, y], expected_identity)
                if case == "match_mixed":
                    self.assertEqual(list(actual.values()).count("重复玩家#例42"), 2)
                    self.assertNotIn("malformed-fixture", repr(actual))
                self.assertNotIn("view_match_riot_ids", battle_structured_result(payload))
                self.assertNotIn("synthetic-peer", repr(actual))

    def test_match_display_identity_is_optional_and_rejects_malformed_values(self):
        for value, expected in (
            ("  玩家・Étoile # 青空42 ", "玩家・Étoile#青空42"),
            ("سمّاء#العالم", "سمّاء#العالم"),
            ("玩家", ""), ("玩家#", ""), ("#青空42", ""), (" # ", ""),
            ("Name#Tag#Extra", ""), ("玩家\n#青空42", ""), ("玩家\u202e#青空42", ""),
            ("＊＊＊#青空42", ""), ("玩家#***", ""),
            ("长" * 129 + "#TAG", ""), (None, ""), ({"name": "玩家"}, ""), (1234, ""),
        ):
            with self.subTest(value=value):
                self.assertEqual(cross_image._bdu_match_identity(value), expected)

    def test_match_projection_uses_only_a_matching_profile_spelling(self):
        payload = next(p for case, p, _annotations in payloads() if case == "match_hextech")
        row = payload["view_match"]
        intent = BattleQueryIntent(view="match", mode="hextech", match_index=1)
        key = row["platform_id"], row["match_id"]
        for profile_name, expected in ((NAME, NAME), ("Other#Fixture", NAME.lower()), (None, NAME.lower())):
            with self.subTest(profile_name=profile_name):
                projection = select_battle_view(
                    {**payload, "name": profile_name}, intent, name=NAME.lower(), match_key=key,
                )
                self.assertEqual(projection["view_match_player"], expected)
                self.assertIs(projection["view_match"], row)
                self.assertNotIn("view_match_player", battle_structured_result(projection))

    def test_local_icon_hit_and_absent_metadata_do_not_change_business_data(self):
        payload = next(p for case, p, _ in payloads() if case == "match_hextech")
        before = repr(payload)
        icon = io.BytesIO()
        Image.new("RGB", (32, 32), (255, 0, 255)).save(icon, format="PNG")
        requested = cross_image._item_icon_url(3031)
        ctx = SimpleNamespace(image_asset_cache=Mock())
        ctx.image_asset_cache.get.side_effect = lambda key: icon.getvalue() if key.endswith(requested) else None
        cached = render(ctx, payload)
        missing = render(SimpleNamespace(), payload)
        self.assertEqual(cached.status_code, 200)
        self.assertEqual(missing.status_code, 200)
        ctx.image_asset_cache.get.assert_any_call("image_asset:" + requested)
        self.assertNotEqual(cached.body, missing.body)
        self.assertEqual(repr(payload), before)

    def test_empty_analytics_and_failed_dedicated_fallback(self):
        views = {case: payload for case, payload, _ in payloads()}
        with patch("renderers.cross_image.build_query_text_card_response",
                   side_effect=AssertionError("empty analytics use the dedicated layout")) as generic:
            for view in ("ranked", "champions", "performance", "modes"):
                with self.subTest(view=view):
                    empty = {**views[view], "view_rows": [], "view_ranked": [],
                             "view_champions": [], "view_modes": {}, "history_available": False}
                    self.assertEqual(render(render_context(), empty).status_code, 200)
        generic.assert_not_called()
        with patch("renderers.cross_image._bdu_match", side_effect=RuntimeError("fixture render failure")):
            fallback = render(render_context(), views["match_hextech"])
        self.assertEqual(fallback.status_code, 200)
        with Image.open(io.BytesIO(fallback.body)) as png:
            self.assertEqual(png.width, 920)


class BattleVisualizationDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_canonical_and_released_match_commands_share_an_image_and_upstream_fetch(self):
        name, tag = NAME.split("#")
        basic = profile(gameName=name, tagLine=tag, name=NAME, puuid="self", _resolved_puuid="self",
                        privacy="undocumented-value")
        ctx = context(upstream(basic, example_history()))
        ctx.cross_cache = render_context().cross_cache
        app = FastAPI()
        app.state.ctx = ctx
        app.include_router(router)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
            for path, protocol, list_parameters, match_parameters in (
                ("/api/v1/query", "lol-query.v1", {"view": "list", "mode": "hextech"},
                 {"view": "match", "mode": "hextech", "match_index": 1}),
                ("/api/v1/groupguard/query", "groupguard-query-delivery.v1", {"query_tail": "海克斯 列表"},
                 {"query_tail": "海克斯 第一场"}),
            ):
                with self.subTest(path=path):
                    base = {"protocol": protocol, "feature": "battle", "request_id": "render-contract"}
                    listed = await client.post(path, json={
                        **base, "parameters": {"name": NAME, **list_parameters}, "preferred": "text",
                    })
                    self.assertEqual(listed.status_code, 200)
                    token = listed.json()["meta"]["battle_context"]
                    query = {**base, "parameters": {"name": NAME, **match_parameters, "battle_context": token}}
                    with patch("routers.groupguard_delivery.build_bdu_image_response",
                               wraps=cross_image.build_bdu_image_response) as renderer:
                        match = await client.post(path, json={**query, "preferred": "image"})
                    renderer.assert_called_once()
                    labels = renderer.call_args.args[1]["view_match_riot_ids"]
                    self.assertEqual(labels[1], "月光漫游1#例131")
                    text = await client.post(path, json={**query, "preferred": "text"})
                    self.assertEqual(text.status_code, 200)
                    self.assertNotIn(labels[1], str(text.json()))
                    if protocol == "lol-query.v1":
                        structured = await client.post(path, json={**query, "preferred": "structured"})
                        self.assertEqual(structured.status_code, 200)
                        self.assertNotIn(labels[1], str(structured.json()))
                    self.assertEqual(match.status_code, 200)
                    body = match.json()
                    self.assertEqual(body["protocol"], protocol)
                    self.assertEqual(body["meta"]["view"], "match")
                    self.assertEqual(body["client_request_id"], "render-contract")
                    segment = body["delivery"]["segments"][0]
                    png = base64.b64decode(segment["data"], validate=True)
                    self.assertEqual(segment["sha256"], hashlib.sha256(png).hexdigest())
                    with Image.open(io.BytesIO(png)) as decoded:
                        self.assertEqual(decoded.width, 720)
                        self.assertLess(decoded.height, 800)
        ctx.so1_client.query_summoner.assert_awaited_once()
        ctx.ensure_db.assert_not_called()
