from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Mapping

from services.lol_static import REGION_CODE_NAMES

from utils.time_utils import format_duration


# Business intent is separate from transport output (text/image/forward).
# Keep this contract centralized; clients send the unmodified command tail.
BATTLE_QUERY_VERSION = 1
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


@dataclass(frozen=True)
class BattleQueryIntent:
    region: str = ""
    view: str = "overview"
    mode: str = ""
    match_index: int | None = None


def parse_battle_query_tail(tail: Any, *, region: str = "") -> BattleQueryIntent:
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
    if mode and view not in {"overview", "list", "match", "champions", "performance"}:
        raise ValueError("该查询内容不支持模式组合")
    return BattleQueryIntent(region=explicit, view=view, mode=mode, match_index=index)


def battle_help_text() -> str:
    return (
        "战绩查询用法\n"
        "查战绩 玩家ID#TAG [大区] [模式] [内容]\n"
        "内容：列表 / 第N场 / 排位 / 英雄 / 表现 / 模式 / 时间 / 帮助\n"
        "模式：海克斯 / 单双排 / 灵活 / 大乱斗 / 竞技场\n"
        "示例：查战绩 张三#12345 海克斯 表现"
    )


def _text(value: Any, fallback: str = "-") -> str:
    rendered = str(value or "").strip()
    return rendered or fallback


def _number(value: Any, fallback: str = "-") -> str:
    if isinstance(value, bool):
        return fallback
    if isinstance(value, (int, float)):
        return str(value)
    rendered = str(value or "").strip()
    return rendered or fallback


def format_battle_time_text(payload: Mapping[str, Any]) -> str:
    stamp = payload.get("last_game_time_ms")
    absolute = _text(payload.get("last_online_time"), "暂无有效记录")
    lines = [_text(payload.get("name"), "未知召唤师")]
    if isinstance(stamp, int) and not isinstance(stamp, bool) and stamp > 0:
        elapsed = max(0, (int(time.time() * 1000) - stamp) // 1000)
        if elapsed < 60:
            relative = "不到1分钟前"
        elif elapsed < 3600:
            relative = f"{elapsed // 60}分钟前"
        elif elapsed < 86400:
            relative = f"{elapsed // 3600}小时前"
        else:
            relative = f"{elapsed // 86400}天前"
        lines.extend([f"最后对局：{relative}", f"{absolute}（北京时间）"])
    else:
        lines.append("最后对局：暂无有效记录")
    return "\n".join(lines)


def format_battle_text(payload: Mapping[str, Any]) -> str:
    rows = payload.get("recent_matches") if isinstance(payload.get("recent_matches"), list) else []
    rows = [row for row in rows[:10] if isinstance(row, Mapping)]
    lines = [
        f"战绩查询｜{_text(payload.get('name'), '未知召唤师')}",
        f"大区：{_text(payload.get('region'), '未指定')}",
        f"等级：{_number(payload.get('level'))}",
        f"段位：{_text(payload.get('rank'), '未定级')}",
        f"近期胜率：{_text(payload.get('winrate_recent'), '未知')}",
        f"近期平均 KDA：{_number(payload.get('avg_kda_recent'))}",
        f"最后对局活动：{_text(payload.get('last_online_time'), '未知')}",
        "",
    ]
    if not rows:
        lines.append("暂无可用对局记录")
    for index, row in enumerate(rows, start=1):
        result = "胜利" if bool(row.get("win")) else "失败"
        champion = _text(row.get("champion"), "未知英雄")
        kills = _number(row.get("kills"), "0")
        deaths = _number(row.get("deaths"), "0")
        assists = _number(row.get("assists"), "0")
        kda = _number(row.get("kda"), "0")
        queue = _text(row.get("queue"), "未知模式")
        duration = format_duration(row.get("duration"))
        game_time = _text(row.get("game_time"), "未知时间")
        lines.append(
            f"{index}. {result}｜{champion}｜{kills}/{deaths}/{assists}｜KDA {kda}"
        )
        lines.append(f"   {queue}｜{duration}｜{game_time}")

    if bool(payload.get("is_stale")) or str(payload.get("source") or "") == "snapshot":
        updated = _text(payload.get("snapshot_updated_at"), "最近有效时间未知")
        lines.extend(["", f"数据状态：上游暂不可用，正在使用历史快照（{updated}）"])
    return "\n".join(lines).strip()


def battle_meta(payload: Mapping[str, Any], *, delivery_fallback: str = "") -> Dict[str, Any]:
    rows = payload.get("recent_matches") if isinstance(payload.get("recent_matches"), list) else []
    return {
        **({"battle_query_version": BATTLE_QUERY_VERSION} if payload.get("battle_query_version") == BATTLE_QUERY_VERSION else {}),
        "source": str(payload.get("source") or ""),
        "stale": bool(payload.get("is_stale") or str(payload.get("source") or "") == "snapshot"),
        "updated_at": str(payload.get("snapshot_updated_at") or ""),
        "cache_expires_in": int(payload.get("cache_expires_in") or 0),
        "count": len(rows),
        "player": {
            "name": str(payload.get("name") or ""),
            "region": str(payload.get("region") or ""),
            "rank": str(payload.get("rank") or ""),
        },
        "delivery_fallback": str(delivery_fallback or ""),
    }
