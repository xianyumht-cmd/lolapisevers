from __future__ import annotations

import re
import uuid
from typing import Any

from services.battle_delivery import BattleQueryIntent, MODE_FILTER_VIEWS
from services.lol_static import REGION_CODE_NAMES

DELIVERY_PROTOCOL = "groupguard-query-delivery.v1"
MAX_CLIENT_REQUEST_ID_CHARS = 128
MAX_TEXT_CHARS = 20_000
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGE_BASE64_CHARS = 16 * 1024 * 1024
MAX_FORWARD_NODES = 32
MAX_FORWARD_NODE_TEXT_CHARS = 4_000
MAX_RESPONSE_BYTES = 20 * 1024 * 1024

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")

FEATURE_ALIASES = {
    "shard": "shard",
    "shard_query": "shard",
    "collection": "shard",
    "合集": "shard",
    "查合集": "shard",
    "aram": "aram",
    "aram_augments": "aram",
    "海符榜": "aram",
    "海克斯": "aram",
    "lolban": "lolban",
    "ban": "lolban",
    "查封号": "lolban",
    "battle": "battle",
    "cross": "battle",
    "cross_query": "battle",
    "查战绩": "battle",
    "scammer": "scammer",
    "scammer_query": "scammer",
    "查骗子": "scammer",
    "peer": "peer",
    "peer_query": "peer",
    "查同行": "peer",
    "dynamic": "dynamic",
    "dynamic_query": "dynamic",
}

REPORT_FEATURE_ALIASES = {
    "scammer_report": "scammer_report",
    "举报骗子": "scammer_report",
    "peer_report": "peer_report",
    "举报同行": "peer_report",
}


def canonical_feature(value: Any) -> str:
    return FEATURE_ALIASES.get(str(value or "").strip().lower(), "")


def canonical_report_feature(value: Any) -> str:
    return REPORT_FEATURE_ALIASES.get(str(value or "").strip().lower(), "")


def validate_request_id(
    value: Any,
    *,
    required: bool = False,
    generate_if_blank: bool = False,
) -> str:
    text = str(value or "").strip()
    if not text:
        if required:
            raise ValueError("request_id 不能为空")
        return uuid.uuid4().hex if generate_if_blank else ""
    if not _REQUEST_ID_RE.fullmatch(text):
        raise ValueError("request_id 只能包含字母、数字、点、横线、下划线和冒号，长度为 1-128")
    return text


# Released GroupGuard command grammar. The canonical route never uses this adapter.
_BATTLE_VIEWS = {
    "列表": "list", "详细列表": "list", "近期战绩": "list",
    "排位": "ranked", "段位": "ranked",
    "英雄": "champions", "英雄池": "champions", "常用英雄": "champions",
    "表现": "performance", "贡献": "performance", "数据分析": "performance",
    "模式": "modes", "时间": "time", "帮助": "help",
}
_BATTLE_MODES = {
    "海克斯": "hextech", "海克斯乱斗": "hextech",
    "单双排": "solo", "单双排位": "solo",
    "灵活": "flex", "灵活组排": "flex",
    "大乱斗": "aram", "极地大乱斗": "aram",
    "竞技场": "arena", "斗魂竞技场": "arena",
}
_CN_INDEX = dict(zip(
    ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
     "十一", "十二", "十三", "十四", "十五"), range(1, 16)
))
_MATCH_INDEX_RE = re.compile(r"第([0-9]{1,2}|[一二三四五六七八九十]{1,3})场\Z")
_REGION_ALIASES = {**{code.lower(): code for code in REGION_CODE_NAMES},
                   **{name: code for code, name in REGION_CODE_NAMES.items()}}


def parse_legacy_battle_tail(tail: Any, *, region: str = "") -> BattleQueryIntent:
    """Parse at most one mode and one view; reject ambiguous or unknown tokens.

    Legacy callers without query_tail retain their explicit region parameter.
    The new tail may start with a known region code or localized region name.
    No user text is treated as an upstream region by default.
    """
    if not isinstance(tail, str) or len(tail) > 128:
        raise ValueError("战绩查询后缀格式错误")
    if any(ord(char) < 32 or ord(char) == 127 for char in tail):
        raise ValueError("战绩查询后缀格式错误")
    tokens = tail.strip().split()
    explicit = str(region or "").strip()
    if tokens and tokens[0].lower() in _REGION_ALIASES:
        selected = _REGION_ALIASES[tokens.pop(0).lower()]
        if explicit and _REGION_ALIASES.get(explicit.lower(), explicit) != selected:
            raise ValueError("大区参数冲突")
        explicit = selected
    mode = ""
    view = "overview"
    index = None
    for token in tokens:
        if token in _BATTLE_MODES:
            if mode:
                raise ValueError("只能指定一个游戏模式")
            mode = _BATTLE_MODES[token]
            continue
        matched = _MATCH_INDEX_RE.fullmatch(token)
        if matched or re.fullmatch(r"[0-9]{1,2}", token):
            number = matched.group(1) if matched else token
            if view != "overview":
                raise ValueError("只能指定一种战绩查询内容")
            index = int(number) if number.isascii() and number.isdigit() else _CN_INDEX.get(number)
            if index is None or not 1 <= index <= 15:
                raise ValueError("对局序号必须为1至15")
            view = "match"
            continue
        candidate = _BATTLE_VIEWS.get(token)
        if not candidate:
            raise ValueError("不支持的战绩查询后缀，请使用查战绩 帮助")
        if view != "overview":
            raise ValueError("只能指定一种战绩查询内容")
        view = candidate
    if mode and view not in MODE_FILTER_VIEWS:
        raise ValueError("该查询内容不支持模式组合")
    return BattleQueryIntent(region=explicit, view=view, mode=mode, match_index=index)


def legacy_battle_help_text() -> str:
    return (
        "战绩查询用法\n"
        "查战绩 玩家ID#TAG [大区] [模式] [内容]\n"
        "内容：列表 / 第N场 / 排位 / 英雄 / 表现 / 模式 / 时间 / 帮助\n"
        "模式：海克斯 / 单双排 / 灵活 / 大乱斗 / 竞技场\n"
        "示例：查战绩 张三#12345 海克斯 表现"
    )
