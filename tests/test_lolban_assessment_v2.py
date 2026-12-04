import copy
import itertools
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import groupguard_delivery, lolban, query_admin
from services.api_parser_center import (
    LolBanAssessmentError, LolBanQueryError, ProviderExecution, normalize_lolban_details,
    parse_response, to_lolban_payload, validate_config,
)
from services.lolban_service import (
    LOL_BAN_SNAPSHOT_SOURCE_ID, LolBanProvider, LolBanService, apply_compat_payload,
    clean_payload, format_lolban_text,
)
from services.persistent_snapshot_store import PersistentSnapshotStore
from services.service_quality import QualityMiddleware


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
SECURITY_NOTICE = {
    "type": 3, "rule_name": "time_10480_4", "model": 1, "title": "游戏温馨提示",
    "msg": "您的账号因为信用分低或检测到异常游戏行为，需要验证才能进入游戏，点击去验证按钮查看验证方式",
    "data": "", "ratio": 0.0, "rule_family": "hnt", "history_punish_list": [],
}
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
        payload = convert([])
        self.assertEqual(payload["data"]["account_status"], "normal")
        self.assertEqual(payload["data"]["login_status"], "no_requirement_reported")
        self.assertIn("账号状态：正常", format_lolban_text(payload))
        payload = convert([NOTICE])
        self.assertEqual(payload["data"]["account_status"], "normal")
        self.assertEqual(payload["data"]["login_status"], "unconfirmed")
        self.assertEqual(payload["data"]["notices"][0]["type"], "parental_control")
        self.assertIn("家长守护提示", format_lolban_text(payload))
        self.assertNotIn("账号状态：正常", format_lolban_text(payload))

    def test_security_verification_is_separate_from_punishment(self):
        payload = convert([SECURITY_NOTICE])
        data = payload["data"]
        self.assertEqual((data["status"], data["account_status"]), ("正常", "normal"))
        self.assertEqual((data["login_status"], data["query_status"]), ("verification_required", "success"))
        self.assertEqual(data["notices"][0]["type"], "security_verification")
        text = format_lolban_text(payload)
        self.assertIn("未发现封禁或冻结", text)
        self.assertIn("需要验证后才能进入游戏", text)
        self.assertIn("信用分低或检测到异常游戏行为", text)
        legacy = apply_compat_payload(payload, "napcat")["data"]
        self.assertEqual(legacy["status"], "正常")
        self.assertIn("需要验证", legacy["banmsg"])
        self.assertEqual(legacy["notices"], data["notices"])

    def test_rule_names_enrich_only_the_categories_established_by_type(self):
        rules = ["safe_ban", "lol_freeze", "login_17_13", "time_10480_4"]
        rules.extend(f"unseen_{i:03d}_v{i % 17}" for i in range(96))
        for rule in rules:
            with self.subTest(rule=rule):
                punishment = convert([{**BAN, "rule_name": rule}])["data"]
                self.assertEqual(punishment["status"], "封禁")
                self.assertEqual(punishment["punishments"][0]["rule_name"], rule)
                self.assertFalse(punishment["notices"])
                notice = convert([{**NOTICE, "rule_name": rule, "msg": "登录需要进一步确认"}])["data"]
                self.assertEqual(notice["query_status"], "success")
                self.assertEqual(notice["notices"][0]["rule_name"], rule)
                self.assertFalse(notice["punishments"])
                if rule.startswith("unseen"):
                    self.assertEqual(notice["notices"][0]["type"], "unknown")
                    self.assertEqual(notice["login_status"], "unconfirmed")
                    self.assertEqual(punishment["account_status"], "restricted")

    def test_array_order_preserves_all_semantics_and_legacy_summary(self):
        unknown_notice = {**NOTICE, "rule_name": "new_notice"}
        newer_ban = {**BAN, "start_stmp": "1796356717"}
        for instructions in itertools.permutations([BAN, newer_ban, FREEZE, unknown_notice, SECURITY_NOTICE]):
            data = convert(list(instructions))["data"]
            self.assertEqual(data["account_status"], "multiple")
            self.assertEqual(data["login_status"], "verification_required")
            self.assertEqual(data["ban_time"], "1796356717")
            self.assertCountEqual([item["type"] for item in data["punishments"]], ["ban", "ban", "freeze"])
            self.assertCountEqual([item["type"] for item in data["notices"]], ["unknown", "security_verification"])

    def test_normalization_and_cleanup_are_idempotent_and_redact_free_text(self):
        for title, message in (
            ("WeGame登录提示", "https://verification.example.invalid/callback"),
            ("trace_id：private-sample", "验证码：8719"),
            ("[CQ:at,qq=10000099]", "Authorization: Bearer sample"),
            ("<b>登录提示</b>", "私人验证编号10000099"),
        ):
            payload = convert([FREEZE, SECURITY_NOTICE, {"type": 3, "rule_name": "new_notice", "title": title, "msg": message}])
            data = payload["data"]
            self.assertEqual(normalize_lolban_details(data), {k: v for k, v in data.items() if k != "qq"})
            self.assertEqual(payload, clean_payload(QQ, payload))
            self.assertEqual(data["notices"][-1]["title"], "游戏登录提示")
            self.assertEqual(data["notices"][-1]["message"], "")
            text = format_lolban_text(payload)
            self.assertIn("账号状态：冻结", text)
            self.assertIn("需要验证后才能进入游戏", text)
            self.assertNotIn(title, str(payload) + text)
            self.assertNotIn(message, str(payload) + text)

    def test_ban_with_generic_notice_keeps_existing_ban_format(self):
        payload = convert([BAN, {"type": 3, "rule_name": "new_notice", "title": "账号提醒", "msg": "请确认游戏规则"}])
        text = format_lolban_text(payload)
        self.assertIn("账号状态：封禁", text)
        self.assertIn("封禁时长：1095天", text)
        self.assertIn("登录提示：账号提醒", text)
        self.assertIn("请确认游戏规则", text)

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
        for items in (None, {}, [None], [{"type": 9}], [{"type": 3}], [{"type": 3, "msg": {}}], [NOTICE, {"type": 9}]):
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
        with self.assertRaises(LolBanQueryError) as error:
            parse_response(PROFILE, response([]), status_code=500)
        self.assertEqual(error.exception.code, "temporarily_unavailable")
        with self.assertRaises(LolBanAssessmentError):
            to_lolban_payload("10000002", parse_response(PROFILE, response([])))

    def test_known_punishment_with_unknown_instruction_remains_positive(self):
        for other in ({"type": 99}, None, {"type": 3, "msg": []}):
            for instructions in ([FREEZE, other], [other, FREEZE]):
                payload = convert(instructions)
                self.assertEqual(payload["data"]["account_status"], "frozen")
                self.assertEqual(payload["data"]["query_status"], "partial")

    def test_contradictory_restored_assessment_cannot_become_clear(self):
        with self.assertRaises(LolBanAssessmentError):
            normalize_lolban_details({"status": "封禁", "punishments": [], "notices": []})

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
            execution = ProviderExecution(200, 1, "application/json", response([FREEZE, SECURITY_NOTICE, NOTICE]), "")
            with patch("services.lolban_service.execute_request", return_value=execution):
                live, source, _ = service._query_sync(QQ)
                self.assertEqual(source, "live")
                self.assertEqual(live["data"]["account_status"], "frozen")
                cached, source, _ = service._query_sync(QQ)
                self.assertEqual(source, "cache")
                self.assertEqual(cached["data"], live["data"])
            self.assertEqual(fallback.calls, 0)
            restarted = LolBanService([self.provider(), fallback], snapshot_store=store)
            with patch("services.lolban_service.execute_request", side_effect=ConnectionError):
                stale, source, _ = restarted._query_sync(QQ)
            self.assertEqual(source, "stale")
            self.assertEqual(stale["data"]["account_status"], "frozen")
            self.assertEqual(stale["data"], live["data"])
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
                with self.assertRaises(LolBanQueryError) as error:
                    service._query_sync(QQ)
            self.assertEqual(error.exception.code, "temporarily_unavailable")
            self.assertEqual(service.health()["stale_cache_entries"], 0)

    def test_original_v2_snapshot_preserves_known_notice_and_conservative_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PersistentSnapshotStore(Path(tmp))
            payload = convert([FREEZE, NOTICE, {"type": 99}])
            data = payload["data"]
            data["notices"] = [{"rule_name": "login_17_13", "title": "家长守护提示"}]
            del data["unclassified_instructions"], data["login_status"]
            store.save(LOL_BAN_SNAPSHOT_SOURCE_ID, {"assessment_version": 2, "entries": [{
                "qq": QQ, "captured_at_epoch": time.time(), "payload": payload,
            }]})
            service = LolBanService([self.provider()], snapshot_store=store)
            with patch("services.lolban_service.execute_request", side_effect=ConnectionError):
                stale, source, _ = service._query_sync(QQ)
            self.assertEqual(source, "stale")
            self.assertEqual(stale["data"]["notices"][0]["type"], "parental_control")
            self.assertEqual(stale["data"]["query_status"], "partial")

    def test_legacy_positive_remains_usable(self):
        service = LolBanService([self.provider(), LegacyProvider("封禁")], snapshot_store=None)
        with patch("services.lolban_service.execute_request", side_effect=ConnectionError):
            payload, source, _ = service._query_sync(QQ)
        self.assertEqual(source, "live")
        self.assertEqual(payload["data"]["status"], "封禁")


class LolBanDeliveryTests(unittest.TestCase):
    def setUp(self):
        provider = LolBanProvider("wegame", URL, method="POST", json_body={"openid": "$qq"}, parser=OLD_PARSER)
        self.service = LolBanService([provider], snapshot_store=None)
        app = FastAPI()
        for router in (lolban.router, groupguard_delivery.router, query_admin.router):
            app.include_router(router)
        self.events = []
        app.state.quality_writer = type("Writer", (), {"submit": lambda _, event: self.events.append(event)})()
        app.add_middleware(QualityMiddleware)
        self.client = self.enterContext(TestClient(app))
        for module in (lolban, groupguard_delivery):
            self.enterContext(patch.object(module, "get_lolban_service", return_value=self.service))
        self.enterContext(patch.object(query_admin, "require_control_access"))
        self.enterContext(patch.object(query_admin, "_select_provider", return_value=(provider, 1)))

    def groupguard(self, qq=QQ):
        return self.client.post("/api/v1/groupguard/query", json={
            "feature": "lolban", "parameters": {"qq": qq}, "preferred": "text",
            "capabilities": {"text": True},
        })

    def test_security_notice_succeeds_in_main_groupguard_and_webui(self):
        upstream = response([SECURITY_NOTICE, {"type": 3, "rule_name": "new_notice", "msg": "账号提示"}])
        execution = ProviderExecution(200, 1, "application/json", upstream, "")
        with patch("services.lolban_service.execute_request", return_value=execution) as request:
            main = self.client.get("/lolban", params={"qq": QQ, "output": "json", "compat": "napcat"})
            text = self.client.get("/api/v2/lolban", params={"qq": QQ})
            delivery = self.groupguard()
            diagnostic = self.client.post("/admin/query/lolban/provider-test", json={"qq": QQ, "provider_id": "wegame"})
            self.assertEqual(request.call_count, 2)  # First live request and explicit provider diagnostic.
        data = main.json()["data"]
        envelope = delivery.json()
        self.assertEqual((main.status_code, text.status_code, delivery.status_code), (200, 200, 200))
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["delivery"]["segments"][0]["text"], text.text)
        self.assertEqual(envelope["meta"]["login_status"], data["login_status"])
        self.assertEqual(envelope["meta"]["punishment_status"], data["account_status"])
        self.assertEqual(diagnostic.json()["result"]["data"]["notices"], data["notices"])
        self.assertNotIn("wegame", main.text.lower())
        self.assertNotIn("wegame", delivery.text.lower())
        self.assertNotIn("synthetic-private-trace", diagnostic.text)
        counters = self.service.health()["assessment_counters"]
        self.assertEqual(counters["unknown_notice"], 1)
        self.assertEqual(counters["security_verification"], 1)
        self.assertEqual(counters["invalid_contract"], 0)
        self.assertEqual([event["outcome"] for event in self.events], ["success"] * 3)

    def test_public_error_codes_match_without_leaking_upstream_content(self):
        scenarios = [
            ("assessment_unavailable", response([{"type": 9}]), None),
            ("invalid_response", {**response([]), "gameid": 99}, None),
            ("invalid_response", {**response([]), "openid": "10000002"}, None),
            ("temporarily_unavailable", None, ConnectionError("private verification URL")),
        ]
        for code, raw, exc in scenarios:
            with self.subTest(code=code, raw=raw), patch(
                "services.lolban_service.execute_request",
                side_effect=exc, return_value=ProviderExecution(200, 0, "application/json", raw, ""),
            ):
                main = self.client.get("/lolban", params={"qq": QQ, "output": "json"})
                text = self.client.get("/lolban", params={"qq": QQ})
                delivery = self.groupguard()
                self.assertEqual(main.status_code, 503)
                self.assertEqual(delivery.status_code, main.status_code)
                self.assertFalse(delivery.json()["ok"])
                self.assertEqual(delivery.json()["error"]["code"], code)
                self.assertEqual(main.json()["error_code"], code)
                self.assertEqual(text.headers["x-query-error-code"], code)
                self.assertEqual(delivery.json()["error"]["user_message"], text.text)
                self.assertNotIn("private verification URL", main.text + delivery.text)
                quality_code = "upstream_5xx" if code == "temporarily_unavailable" else code
                self.assertEqual([event["error_code"] for event in self.events[-3:]], [quality_code] * 3)
        invalid = self.client.get("/lolban", params={"output": "json"})
        delivery = self.groupguard("")
        self.assertEqual(invalid.status_code, delivery.status_code)
        self.assertEqual(invalid.json()["error_code"], delivery.json()["error"]["code"])


if __name__ == "__main__":
    unittest.main()
