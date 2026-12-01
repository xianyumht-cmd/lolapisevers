import unittest

from services.api_parser_center import to_lolban_payload
from services.lolban_service import clean_payload, format_lolban_text


class LolBanReasonOutputTests(unittest.TestCase):
    def test_current_production_shape_outputs_reason_without_source(self):
        payload = clean_payload(
            "97077000",
            {
                "code": 200,
                "by": "q.lolmap.cn",
                "data": {
                    "qq": "97077000",
                    "ban_time": "2031-1-2 14:03:37",
                    "end_time": "1987天2小时32分41秒",
                    "ban_reason": "游戏环境异常：检测到违规软件加载",
                    "status": "封禁",
                },
                "msg": "此账号已被封禁",
            },
        )

        text = format_lolban_text(payload)

        self.assertIn("封禁原因：游戏环境异常：检测到违规软件加载", text)
        self.assertIn("封禁时间：2031-1-2 14:03:37", text)
        self.assertIn("剩余时间：1987天2小时32分41秒", text)
        self.assertNotIn("q.lolmap.cn", text)
        self.assertNotIn("接口来源", text)
        self.assertNotIn("Provider", text)
        self.assertEqual(payload["by"], "configured-provider")

    def test_missing_reason_is_explicit(self):
        payload = clean_payload(
            "97077000",
            {
                "code": 200,
                "data": {"qq": "97077000", "status": "封禁"},
                "msg": "此账号已被封禁",
            },
        )

        self.assertIn("第三方接口未提供封禁原因", format_lolban_text(payload))


    def test_wegame_epoch_and_duration_are_humanized(self):
        payload = clean_payload(
            "3834833723",
            {
                "data": {
                    "qq": "3834833723",
                    "status": "封禁",
                    "ban_reason": "修改游戏客户端",
                    "ban_time": "1796119279",
                    "ban_duration": "94608000",
                },
                "msg": "此账号已被封禁",
            },
        )

        text = format_lolban_text(payload)

        self.assertIn("封禁时间：2026-12-01 18:01:19", text)
        self.assertIn("封禁时长：1095天", text)
        self.assertIn("解封时间：2029-11-30 18:01:19", text)

    def test_parser_public_text_also_humanizes_ban_duration(self):
        payload = to_lolban_payload(
            "3834833723",
            {
                "fields": {
                    "status": "封禁",
                    "ban_time": "1796119279",
                    "ban_duration": "94608000",
                    "ban_reason": "修改游戏客户端",
                },
                "public_text": (
                    "账号封禁查询结果\\n\\n"
                    "QQ号码：3834833723\\n账号状态：封禁\\n"
                    "封禁原因：修改游戏客户端\\n"
                    "封禁时间：1796119279\\n剩余时间："
                ),
            },
        )

        text = format_lolban_text(payload)

        self.assertIn("封禁时间：2026-12-01 18:01:19", text)
        self.assertIn("封禁时长：1095天", text)
        self.assertIn("解封时间：2029-11-30 18:01:19", text)
        self.assertIn("剩余时间：", text)

    def test_text_timestamp_is_preserved_without_duration_lines(self):
        payload = clean_payload(
            "3834833723",
            {
                "data": {
                    "qq": "3834833723",
                    "status": "封禁",
                    "ban_reason": "修改游戏客户端",
                    "ban_time": "2026-12-05 10:00:00",
                },
                "msg": "此账号已被封禁",
            },
        )

        text = format_lolban_text(payload)

        self.assertIn("封禁时间：2026-12-05 10:00:00", text)
        self.assertNotIn("封禁时长：", text)
        self.assertNotIn("解封时间：", text)

    def test_out_of_range_numeric_timestamp_is_preserved(self):
        payload = clean_payload(
            "3834833723",
            {
                "data": {
                    "qq": "3834833723",
                    "status": "封禁",
                    "ban_reason": "修改游戏客户端",
                    "ban_time": "12345",
                },
                "msg": "此账号已被封禁",
            },
        )

        text = format_lolban_text(payload)

        self.assertIn("封禁时间：12345", text)
        self.assertNotIn("封禁时长：", text)
        self.assertNotIn("解封时间：", text)

    def test_missing_duration_omits_duration_and_unlock_lines(self):
        payload = clean_payload(
            "3834833723",
            {
                "data": {
                    "qq": "3834833723",
                    "status": "封禁",
                    "ban_reason": "修改游戏客户端",
                    "ban_time": "1796119279",
                },
                "msg": "此账号已被封禁",
            },
        )

        text = format_lolban_text(payload)

        self.assertIn("封禁时间：2026-12-01 18:01:19", text)
        self.assertNotIn("封禁时长：", text)
        self.assertNotIn("解封时间：", text)

    def test_normal_account_output_remains_byte_for_byte_unchanged(self):
        payload = clean_payload(
            "97077000",
            {
                "code": 200,
                "data": {"qq": "97077000", "status": "正常"},
                "msg": "此账号状态正常",
            },
        )

        self.assertEqual(
            format_lolban_text(payload),
            "账号封禁查询结果\\n\\nQQ号码：97077000\\n账号状态：正常",
        )

    def test_stale_source_hint_remains_after_humanized_ban_details(self):
        payload = clean_payload(
            "3834833723",
            {
                "data": {
                    "qq": "3834833723",
                    "status": "封禁",
                    "ban_reason": "修改游戏客户端",
                    "ban_time": "1796119279",
                    "ban_duration": "94608000",
                },
                "msg": "此账号已被封禁",
            },
        )
        payload["source"] = "stale"

        text = format_lolban_text(payload)

        self.assertIn("封禁时长：1095天", text)
        self.assertIn("解封时间：2029-11-30 18:01:19", text)
        self.assertIn("提示：上游暂时不可用，当前显示最近一次成功结果", text)
        self.assertLess(text.index("解封时间："), text.index("提示："))

    def test_clean_payload_accepts_duration_aliases(self):
        for key in ("ban_duration", "banDuration", "duration"):
            with self.subTest(key=key):
                payload = clean_payload(
                    "3834833723",
                    {
                        "data": {
                            "qq": "3834833723",
                            "status": "封禁",
                            key: "94608000",
                        },
                        "msg": "此账号已被封禁",
                    },
                )
                self.assertEqual(payload["data"]["ban_duration"], "94608000")

    def test_normal_account_does_not_render_reason(self):
        payload = clean_payload(
            "97077000",
            {
                "code": 200,
                "data": {"qq": "97077000", "status": "正常"},
                "msg": "此账号状态正常",
            },
        )

        text = format_lolban_text(payload)
        self.assertIn("账号状态：正常", text)
        self.assertNotIn("封禁原因", text)


if __name__ == "__main__":
    unittest.main()
