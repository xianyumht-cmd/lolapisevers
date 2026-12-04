# WeGame JudgeLogin 观察契约

记录来源为 PR #129 的脱敏冻结样本、已有封禁和家长守护样本，以及 2026-12-04 生产事故提供的脱敏验证样本。这些是当前观察结果。其他指令类型、规则名和上游字段的完整含义仍待验证。

## 响应与指令

| 字段 | 当前解析要求 |
| --- | --- |
| HTTP 状态、`result` | HTTP 2xx 且 `result` 为整数 0 或十进制字符串 `"0"`。429、5xx 和连接失败归为上游暂不可用。 |
| `gameid`、`openid` | `gameid` 为 26，`openid` 为 5 至 11 位十进制账号且与查询一致。两者接受整数或十进制字符串。 |
| `instructions` | 必须是数组，可为空。每项独立检查，按 `type` 处理完整数组。当前识别整数或十进制字符串 2、3。 |
| `type=2` | 已观察到的处罚类别。字符串规则 `safe_ban` 为封禁，`lol_freeze` 为冻结，其他或不可安全复制的规则为未知处罚。 |
| 处罚明细 | `strategy_desc`、`scene_title`、`scene_detail` 是可选文本。`duration` 为秒，`start_stmp` 为 Unix 秒，`history_count` 为次数。这三个字段仅接受范围内整数或十进制字符串。自助解冻只在明细明确提示时展示。 |
| `type=3` | 已观察到的提示类别。`rule_name`、`title`、`msg` 为可选文本，至少一项包含内容。 `login_17_13` 表示家长守护提示，`time_10480_4` 表示需要安全验证。其他规则作为通用提示保留。 |
| 其他字段 | `data`、`model`、`ratio`、`rule_family`、`history_punish_list`、实名/年龄属性、链接和 trace 字段不参与当前判定，也不进入公开结果。 |

脱敏验证样本及同一响应包含多项证据的示例：

```json
{
  "result": 0,
  "gameid": "26",
  "openid": "10000001",
  "instructions": [
    {
      "type": 3,
      "rule_name": "time_10480_4",
      "title": "游戏温馨提示",
      "msg": "您的账号因为信用分低或检测到异常游戏行为，需要验证才能进入游戏"
    },
    {
      "type": 2,
      "rule_name": "lol_freeze",
      "strategy_desc": "游戏环境异常",
      "scene_title": "系统已自动冻结保护您的账号",
      "scene_detail": "请修改密码并自助解除冻结状态"
    }
  ]
}
```

单独的安全验证提示没有封禁或冻结证据。合并示例用于测试两类证据同时出现，仍需生产样本验证其出现频率。

## 公开语义与兼容

- HTTP 成功和 GroupGuard `ok` 表示查询产出了业务结果。`query_status=partial` 表示处罚子类型或部分指令不可确认，已确认的处罚仍会返回。没有正向处罚且存在未识别类别或畸形指令时，返回 `assessment_unavailable`。身份及响应校验失败返回 `invalid_response`。
- `status` 保留旧二值处罚摘要。旧客户端可能仍把 `正常` 展示为账号正常。须使用精确 `account_status`、`punishments` 和 `login_status` 解读：`verification_required` 表示看到明确的验证要求，`unconfirmed` 表示有其他提示或不完整证据，`no_requirement_reported` 表示此次响应未报告额外登录要求。三个值均不承诺账号实际可登录。
- 多项处罚和提示保留原顺序。旧处罚时间等单值字段优先使用封禁，其次冻结，同类优先最近的开始时间。已知可自助解冻时，文本不将冻结时长呈现为必须等待的时间。
- 公开提示使用固定字段。标题和消息统一做长度、品牌、链接、凭证、编号、HTML 与 CQ 过滤，已知类型可使用安全固定标题。不转发上游报文或验证属性。JSON 保留兼容字段，GroupGuard v1 保留 envelope 结构并在 `meta` 附加精确状态。控制面直连诊断使用同一解析器。
- `temporarily_unavailable` 表示目前无可用的上游结果，`invalid_query` 表示输入无效。业务失败通过主 API JSON `error_code`、纯文本响应头 `X-Query-Error-Code` 和 GroupGuard `error.code` 表达。GroupGuard v1 消费者可读取任意长度受限的字符串错误码，无需升级协议。
- 当前及历史 schema/assessment v2 快照由同一规范化器重建。历史 `partial` 保留不确定性。低覆盖 Provider 和陈旧的无处罚记录仍不能建立当前的账号限制状态。

`tests/test_lolban_assessment_v2.py` 用生成规则名、数组排列、重复规范化、旧快照恢复、诊断和 HTTP/GroupGuard 请求验证这些约束。
