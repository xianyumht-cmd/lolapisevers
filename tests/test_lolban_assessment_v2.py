import copy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from services.api_parser_center import (
    LolBanAssessmentError, ProviderExecution, parse_response, to_lolban_payload, validate_config,
)
from services.lolban_service import (
    LOL_BAN_SNAPSHOT_SOURCE_ID, LolBanProvider, LolBanService, apply_compat_payload,
    clean_payload, format_lolban_text,
)
from services.persistent_snapshot_store import PersistentSnapshotStore


QQ = "10000001"
URL = "https://www.wegame.com.cn/api/rail/rpc/rail.AntiAddictServer.JudgeLogin"
OLD_PARSER = {
    "success": {"path": "result", "op": "eq", "value": 0},
    "outcomes": {
        "hit": {"path": "instructions[0].rule_name", "op": "eq", "value": "safe_ban"},
        "clear": {"path": "result", "op": "eq", "value": 0},
    },
}
PROFILE = {"id": "renamed-provider", "request": {"url": URL, "method": "POST"}, "parser": OLD_PARSER}
NOTICE = {"type": 3, "rule_name": "login_17_13", "title": "", "msg": ""}
FREEZE = {
    "type": 2, "rule_name": "lol_freeze", "title": "账号冻结中", "punish_type": "冻结",
    "duration": "315360000", "start_stmp": "1796356717", "strategy_desc": "游戏环境异常",
    "history_count": 0, "scene_title": "系统已自动冻结保护您的账号",
    "scene_detail": "请修改密码并自助解除冻结状态",
    "scene_url": "https://example.invalid/?applet_code=synthetic-secret",
}
BAN = {"type": 2, "rule_name": "safe_ban", "start_stmp": "1796119279",
       "duration": "94608000", "strategy_desc": "游戏环境异常"}


def response(instructions):
    return {"result": 0, "gameid": "26", "openid": QQ, "instructions": instructions,
            "trace_id": "synthetic-private-trace"}


def convert(instructions):
    return clean_payload(QQ, to_lolban_payload(QQ, parse_response(PROFILE, response(instructions))))


class LegacyProvider:
    name = "legacy"
    url = "https://example.invalid/query"

    def __init__(self, status="正常"):
        self.status = status
        self.calls = 0

    def query(self, qq):
        self.calls += 1
        return {"code": 200, "data": {"qq": qq, "status": self.status}}


class LolBanAssessmentTests(unittest.TestCase):
    def test_freeze_preserves_legacy_status_and_exact_type(self):
        payload = convert([FREEZE])
        data = payload["data"]
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(data["status"], "封禁")
        self.assertEqual(data["account_status"], "frozen")
        self.assertEqual(data["ban_duration"], "315360000")
        self.assertEqual(data["punishments"][0]["history_count"], 0)
        self.assertTrue(data["punishments"][0]["self_service_available"])
        self.assertEqual(apply_compat_payload(payload, "napcat")["data"]["status"], "封禁")
        text = format_lolban_text(payload)
        self.assertIn("账号状态：冻结", text)
        self.assertIn("保护性冻结", text)
        self.assertNotIn("3650天", text)
        self.assertNotIn("解封时间", text)
        self.assertNotIn("synthetic-secret", str(payload))
        self.assertNotIn("synthetic-private-trace", str(payload))
        self.assertNotIn("scene_url", str(payload))

    def test_normal_and_known_notice(self):
        for items in ([], [NOTICE]):
            with self.subTest(items=items):
                payload = convert(items)
                self.assertEqual(payload["data"]["account_status"], "normal")
                self.assertIn("账号状态：正常", format_lolban_text(payload))

    def test_ban_time_preserved(self):
        payload = convert([BAN])
        self.assertEqual(payload["data"]["account_status"], "banned")
        self.assertIn("封禁时长：1095天", format_lolban_text(payload))

    def test_all_array_positions_and_multiple(self):
        payload = convert([NOTICE, NOTICE, NOTICE, NOTICE, FREEZE, BAN])
        self.assertEqual(payload["data"]["account_status"], "multiple")
        self.assertEqual([p["type"] for p in payload["data"]["punishments"]], ["freeze", "ban"])
        self.assertIn("存在多项处罚", format_lolban_text(payload))

    def test_unknown_type_two_is_restricted_not_clear(self):
        payload = convert([{"type": 2, "rule_name": "new_rule"}])
        self.assertEqual(payload["data"]["account_status"], "restricted")
        self.assertEqual(payload["data"]["query_status"], "partial")
        self.assertIn("待确认", format_lolban_text(payload))

    def test_unknown_or_malformed_never_clear(self):
        for items in (None, {}, [None], [{"type": 9}], [{"type": 3, "rule_name": "new_notice"}]):
            with self.subTest(items=items):
                with self.assertRaises(LolBanAssessmentError):
                    convert(items)
        for key in ("instructions", "openid", "gameid"):
            raw = response([])
            raw.pop(key)
            with self.assertRaises(LolBanAssessmentError):
                parse_response(PROFILE, raw)
        for raw in (dict(response([]), result=True), dict(response([]), result=1)):
            with self.assertRaises(LolBanAssessmentError):
                parse_response(PROFILE, raw)
        with self.assertRaises(LolBanAssessmentError):
            parse_response(PROFILE, response([]), status_code=500)
        with self.assertRaises(LolBanAssessmentError):
            to_lolban_payload("10000002", parse_response(PROFILE, response([])))

    def test_known_punishment_with_unknown_instruction_remains_positive(self):
        payload = convert([FREEZE, {"type": 99}])
        self.assertEqual(payload["data"]["account_status"], "frozen")
        self.assertEqual(payload["data"]["query_status"], "partial")

    def test_existing_config_is_effectively_migrated_without_editing_request(self):
        profile = copy.deepcopy(PROFILE)
        profile["enabled"] = True
        cfg = {"schema": "lapi-parser-center.v1", "features": {"lolban": {"providers": [profile]}}}
        actual = validate_config(cfg)["features"]["lolban"]["providers"][0]
        self.assertEqual(actual["parser"], {"mode": "wegame_instructions_v2"})
        self.assertEqual(actual["request"], profile["request"])
        self.assertEqual(profile["parser"], OLD_PARSER)


class LolBanAssessmentServiceTests(unittest.TestCase):
    def provider(self):
        return LolBanProvider("wegame", URL, method="POST", json_body={"openid": "$qq"}, parser=OLD_PARSER)

    def test_live_freeze_cache_and_snapshot_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PersistentSnapshotStore(Path(tmp))
            fallback = LegacyProvider()
            service = LolBanService([self.provider(), fallback], snapshot_store=store)
            execution = ProviderExecution(200, 1, "application/json", response([FREEZE]), "")
            with patch("services.lolban_service.execute_request", return_value=execution):
                live, source, _ = service._query_sync(QQ)
                self.assertEqual(source, "live")
                self.assertEqual(live["data"]["account_status"], "frozen")
                self.assertEqual(service._query_sync(QQ)[1], "cache")
            self.assertEqual(fallback.calls, 0)
            restarted = LolBanService([self.provider(), fallback], snapshot_store=store)
            with patch("services.lolban_service.execute_request", side_effect=ConnectionError):
                stale, source, _ = restarted._query_sync(QQ)
            self.assertEqual(source, "stale")
            self.assertEqual(stale["data"]["account_status"], "frozen")
            self.assertIn("最近一次成功结果", format_lolban_text(stale))

    def test_legacy_clear_cannot_override_missing_restriction_assessment(self):
        fallback = LegacyProvider()
        service = LolBanService([fallback, self.provider()], snapshot_store=None)
        execution = ProviderExecution(200, 1, "application/json", response([{"type": 9}]), "")
        with patch("services.lolban_service.execute_request", return_value=execution):
            with self.assertRaises(LolBanAssessmentError):
                service._query_sync(QQ)
        self.assertEqual(service.health()["assessment_counters"]["insufficient_fallback_clear"], 1)
        self.assertEqual(service.health()["assessment_counters"]["unknown_instruction"], 1)
        self.assertEqual(service.health()["fresh_cache_entries"], 0)

    def test_old_snapshot_cannot_reintroduce_false_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PersistentSnapshotStore(Path(tmp))
            store.save(LOL_BAN_SNAPSHOT_SOURCE_ID, {"entries": [{
                "qq": QQ, "captured_at_epoch": time.time(),
                "payload": {"code": 200, "data": {"qq": QQ, "status": "正常"}},
            }]})
            service = LolBanService([self.provider(), LegacyProvider()], snapshot_store=store)
            with patch("services.lolban_service.execute_request", side_effect=ConnectionError):
                with self.assertRaises(LolBanAssessmentError):
                    service._query_sync(QQ)
            self.assertEqual(service.health()["stale_cache_entries"], 0)

    def test_legacy_positive_remains_usable(self):
        service = LolBanService([self.provider(), LegacyProvider("封禁")], snapshot_store=None)
        with patch("services.lolban_service.execute_request", side_effect=ConnectionError):
            payload, source, _ = service._query_sync(QQ)
        self.assertEqual(source, "live")
        self.assertEqual(payload["data"]["status"], "封禁")


if __name__ == "__main__":
    unittest.main()
