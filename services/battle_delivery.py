from __future__ import annotations

import re
import secrets
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, Mapping

from cache import TTLCache
from services.cross_formatter import BDU_MODE_NAMES, battle_summary
from services.lol_static import REGION_CODE_NAMES, format_last_game_activity

from utils.time_utils import format_duration


BATTLE_QUERY_VERSION = 1
BATTLE_VIEWS = ("overview", "list", "match", "ranked", "champions", "performance", "modes", "time")
BATTLE_MODES = ("hextech", "solo", "flex", "aram", "arena")
MODE_FILTER_VIEWS = ("overview", "list", "match", "champions", "performance")


@dataclass(frozen=True)
class BattleQueryIntent:
    region: str = ""
    view: str = "overview"
    mode: str = ""
    match_index: int | None = None


def canonical_battle_intent(parameters: Mapping[str, Any]) -> tuple[str, BattleQueryIntent]:
    name = parameters.get("name")
    if not isinstance(name, str) or len(name) > 128 or name.count("#") != 1 or not all(
        part.strip() for part in name.split("#")
    ) or any(unicodedata.category(ch) in {"Cc", "Cs"} for ch in name):
        raise ValueError("name must be a player identifier of the form name#tag")
    region = parameters.get("region", "")
    view = parameters.get("view", "overview")
    mode = parameters.get("mode", "")
    index = parameters.get("match_index")
    token = parameters.get("battle_context")
    if "region" in parameters and (not isinstance(region, str) or region not in REGION_CODE_NAMES):
        raise ValueError("unsupported battle region")
    if view not in BATTLE_VIEWS:
        raise ValueError("unsupported battle view")
    if "mode" in parameters and (mode not in BATTLE_MODES or view not in MODE_FILTER_VIEWS):
        raise ValueError("unsupported battle mode or view combination")
    if view == "match":
        if type(index) is not int or not 1 <= index <= 15:
            raise ValueError("match_index must be an integer from 1 to 15")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
            raise ValueError("match requires a valid list context")
    elif {"match_index", "battle_context"} & parameters.keys():
        raise ValueError("match_index and battle_context require the match view")
    return name.strip(), BattleQueryIntent(region, view, mode, index)


def battle_image_annotations(value: Any) -> tuple[str, ...]:
    """Validate the optional, plain-text image footer before querying data."""
    if not isinstance(value, dict) or set(value) != {"lines"}:
        raise ValueError("annotations must contain only lines")
    lines = value["lines"]
    if not isinstance(lines, list) or not 1 <= len(lines) <= 6:
        raise ValueError("annotations require one to six lines")
    result = []
    for line in lines:
        if not isinstance(line, str) or not 1 <= len(line) <= 40 or any(
            unicodedata.category(ch).startswith("C") or unicodedata.category(ch) in {"Zl", "Zp"}
            for ch in line
        ):
            raise ValueError("each annotation line must contain at most 40 printable characters")
        line = unicodedata.normalize("NFC", line).strip()
        if not line or len(line) > 40:
            raise ValueError("each annotation line must contain 1 to 40 characters after normalization")
        result.append(line)
    return tuple(result)


def battle_structured_result(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Project the verified BDU model without returning provider payloads or routing identifiers."""
    view = payload["view"]
    result = {
        "view": view,
        "mode": payload.get("view_mode") or None,
        "last_game_time_ms": payload.get("last_game_time_ms"),
        "data_updated_at_ms": payload.get("data_updated_at_ms"),
    }
    if view == "time":
        return result
    result["history_available"] = payload.get("history_available") is not False
    match = payload.get("view_match")
    if view == "match" and isinstance(match, dict):
        result["match_index"] = payload["view_match_index"]
        result["match"] = {k: v for k, v in match.items() if k not in {"platform_id", "match_id"}}
    elif view == "list":
        result["matches"] = [
            {k: v for k, v in row.items() if k not in {"platform_id", "match_id", "participants"}}
            for row in payload["view_rows"]
        ]
    else:
        columns = {
            "overview": ("summary", "ranked", "modes"),
            "ranked": ("ranked",),
            "champions": ("champions",),
            "performance": ("summary", "modes"),
            "modes": ("modes",),
        }
        result.update({key: payload["view_" + key] for key in columns[view]})
        if not result["history_available"] and "summary" in result:
            result["summary"] = None
            result["modes"] = None
    return result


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
    if payload.get("view") == "time" and payload.get("source") == "cache":
        sampled = format_last_game_activity(payload.get("data_updated_at_ms"))
        if sampled:
            lines.append(f"数据采集：{sampled}（短期缓存）")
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


_BATTLE_CONTEXTS = TTLCache(ttl_seconds=300, max_size=256)


def create_battle_context(name: str, region: str, mode: str, rows: list) -> str:
    token = secrets.token_urlsafe(24)
    _BATTLE_CONTEXTS.set(token, (name, region, mode, tuple(
        (row["platform_id"], row["match_id"]) for row in rows
    )))
    return token


def resolve_battle_context(token: Any, name: str, region: str,
                           mode: str, index: int | None) -> tuple[str, str]:
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
        raise ValueError("请先查询同一玩家的战绩列表，再查询指定场次")
    entry = _BATTLE_CONTEXTS.get(token)
    if not isinstance(entry, tuple) or entry[:3] != (name, region, mode):
        raise ValueError("战绩列表已过期或模式不一致，请重新查询列表")
    keys = entry[3]
    if index is None or not 1 <= index <= len(keys):
        raise ValueError("所选场次不存在，请查看战绩列表")
    return keys[index - 1]


def battle_source_label(payload: Mapping[str, Any]) -> str:
    if payload.get("is_stale") is True:
        return "战绩历史快照"
    if payload.get("history_available") is False and payload.get("view") != "time":
        return "部分数据"
    return {"live": "实时查询", "cache": "短期缓存", "local": "本地帮助"}.get(
        payload.get("source"), "数据状态未知")


def _percent(value: Any) -> str:
    return f"{value:.1f}%" if type(value) in (int, float) else "暂无"


def _kda(row: Mapping[str, Any]) -> str:
    return "/".join(_number(row.get(k)) for k in ("kills", "deaths", "assists"))


def _result(row: Mapping[str, Any]) -> str:
    if row.get("mode") == "arena":
        return f"第{row['placement']}名" if type(row.get("placement")) is int and row["placement"] > 0 else "名次未知"
    return "胜利" if row.get("win") is True else "失败" if row.get("win") is False else "结果未知"


def _streak_text(summary: Mapping[str, Any]) -> str:
    n = summary.get("streak", 0)
    if type(n) is not int or abs(n) < 3:
        return ""
    return ("至少" if summary.get("streak_bounded") else "") + str(abs(n)) + ("连胜" if n > 0 else "连败")


def make_battle_summary_text(rows: list, summary: Mapping[str, Any]) -> str:
    if not rows:
        return "暂无可用近期对局"
    from collections import Counter
    clauses = []
    mode, n = Counter(row.get("mode") for row in rows).most_common(1)[0]
    if mode in BDU_MODE_NAMES and mode != "other" and len(rows) >= 5 and n / len(rows) >= 0.6:
        clauses.append(f"近期以{BDU_MODE_NAMES[mode]}为主")
    streak = _streak_text(summary)
    if streak:
        clauses.append("当前" + streak)
    latest = rows[0]
    multi = latest.get("largest_multi")
    if type(multi) is int and multi in (4, 5):
        clauses.append("最近一场获得" + ("四杀" if multi == 4 else "五杀"))
    if latest.get("damage_rank") == 1:
        clauses.append("最近一场队内伤害最高（含并列）")
    known = summary.get("wins", 0) + summary.get("losses", 0)
    rate = summary.get("winrate")
    if known >= 5 and type(rate) in (int, float):
        if rate >= 70:
            clauses.append("近期已知胜负场次胜率较高")
        elif rate <= 30:
            clauses.append("近期已知胜负场次胜率较低")
    return "，".join(clauses[:3]) if clauses else f"近期共有{len(rows)}场对局记录"


def select_battle_view(payload: Mapping[str, Any], intent: BattleQueryIntent,
                       *, name: str, region: str = "",
                       match_key: tuple[str, str] | None = None) -> Dict[str, Any]:
    model = payload.get("battle_v2")
    if not isinstance(model, dict) or model.get("version") != 2:
        raise ValueError("战绩数据版本不兼容，请稍后重新查询")
    rows = model.get("rows")
    if not isinstance(rows, list):
        raise ValueError("战绩数据不可用")
    if payload.get("history_available") is False and (
        intent.mode or intent.view not in ("overview", "ranked")
    ):
        raise ValueError("近期详细战绩暂不可用，请稍后再试")
    selected = [row for row in rows if not intent.mode or row.get("mode") == intent.mode]
    summary = battle_summary(selected)
    mode_stats = {key: battle_summary([r for r in selected if r.get("mode") == key])
                  for key in BDU_MODE_NAMES if any(r.get("mode") == key for r in selected)}
    result = {**payload, "view": intent.view, "view_mode": intent.mode,
              "view_rows": selected, "view_summary": summary,
              "view_modes": mode_stats, "view_ranked": model.get("ranked", []),
              "view_summary_text": "近期详细战绩暂不可用，基础资料已获取"
              if payload.get("history_available") is False else make_battle_summary_text(selected, summary),
              "battle_query_version": BATTLE_QUERY_VERSION}
    if intent.view == "list":
        result["battle_context"] = create_battle_context(name, region, intent.mode, selected)
    elif intent.view == "match":
        match = next((r for r in selected if (r["platform_id"], r["match_id"]) == match_key), None)
        if match is None:
            raise ValueError("该场对局已不在当前记录中，请重新查询战绩列表")
        result["view_match"] = match
        # Use the provider's spelling only when it agrees with the verified
        # query. Match membership still comes from the normalized target flag.
        profile_name = payload.get("name")
        if not isinstance(profile_name, str) or [
            unicodedata.normalize("NFC", part.strip()).casefold() for part in profile_name.split("#")
        ] != [
            unicodedata.normalize("NFC", part.strip()).casefold() for part in name.split("#")
        ]:
            profile_name = name
        result["view_match_player"] = profile_name
        result["view_match_index"] = intent.match_index
    elif intent.view == "champions":
        groups = {}
        for row in selected:
            key = row.get("champion_id") or row["champion"]
            groups.setdefault(key, []).append(row)
        result["view_champions"] = sorted(
            [{"champion": group[0]["champion"], **battle_summary(group)} for group in groups.values()],
            key=lambda row: (-row["count"], row["champion"])
        )
    return result


def format_battle_view_text(payload: Mapping[str, Any]) -> str:
    view = payload.get("view", "overview")
    rows = payload.get("view_rows") or []
    summary = payload.get("view_summary") or {}
    mode = BDU_MODE_NAMES.get(payload.get("view_mode"), "全部模式")
    count = len(rows)
    lines = [f"战绩查询｜{_text(payload.get('name'))}", f"{mode} · {battle_source_label(payload)}"]
    stamp = payload.get("data_updated_at_ms")
    if stamp:
        lines.append("数据查询时间：" + format_last_game_activity(stamp) + "（北京时间）")
    if payload.get("is_stale"):
        lines.append("历史记录采集：" + _text(payload.get("snapshot_updated_at"), "未知"))
    if view == "overview":
        lines.extend(format_battle_time_text(payload).splitlines()[1:])
        lines.append(f"等级：{_number(payload.get('level'))} · {_text(payload.get('region'))}")
        for rank in payload.get("view_ranked") or []:
            lines.append(f"{_text(rank.get('queue'))}：{_text(rank.get('current'))}｜最高：{_text(rank.get('highest'))}")
        if count:
            lines.append(f"近{count}场：{summary['wins']}胜{summary['losses']}负"
                         + (f" · {summary['unknown']}场胜负不适用/未知" if summary["unknown"] else ""))
            lines.append(f"胜率 {_percent(summary.get('winrate'))} · 场均KDA {_number(summary.get('avg_kda'))}"
                         f" · 参团率 {_percent(summary.get('avg_kp'))}")
            lines.append("胜负序列：" + " ".join("胜" if r.get("win") is True else "负" if r.get("win") is False else "—" for r in rows))
            lines.append("近期模式：" + " / ".join(f"{BDU_MODE_NAMES[k]} {v['count']}场" for k, v in payload["view_modes"].items()))
            row = rows[0]
            lines.append(f"最近一场｜{row['champion']} · {row['queue']} · {_result(row)} · {_kda(row)}")
        else:
            lines.append("近期详细战绩暂不可用" if payload.get("history_available") is False else "暂无可用近期对局")
        lines.append(_text(payload.get("view_summary_text")))
    elif view == "list":
        lines.append(f"近期战绩 · {count}场（最新在前）")
        for i, row in enumerate(rows, 1):
            lines.append(f"#{i:02d} {_result(row)}｜{row['champion']}｜{_kda(row)}｜{row['queue']}")
            lines.append(f"    {row['game_time'] or '时间未知'} · {format_duration(row.get('duration'))} · 伤害 {_number(row.get('damage'))}")
    elif view == "ranked":
        ranks = payload.get("view_ranked") or []
        for rank in ranks:
            lines.extend([rank["queue"] + "｜" + rank["current"],
                          f"最高：{_text(rank.get('highest'))} · 上赛季：{_text(rank.get('previous'))}",
                          f"胜场：{_number(rank.get('wins'))} · 负场：{_number(rank.get('losses'), '暂无可靠数据')}"])
        if not ranks:
            lines.append("暂无可用排位资料")
    elif view == "champions":
        lines.append(f"近{count}场英雄表现（非赛季全量）")
        for row in payload.get("view_champions") or []:
            lines.append(f"{row['champion']}｜{row['count']}场 · {_percent(row['winrate'])} · KDA {_number(row['avg_kda'])}")
    elif view == "modes":
        lines.append(f"近{count}场模式分布")
        for key, row in payload.get("view_modes", {}).items():
            lines.append(f"{BDU_MODE_NAMES[key]}｜{row['count']}场 · 胜率 {_percent(row['winrate'])} · KDA {_number(row['avg_kda'])}")
    elif view == "performance":
        lines.append("分模式统计；均值只用有效字段；0死时KDA分母按1计算")
        for key, row in payload.get("view_modes", {}).items():
            lines.extend([f"{BDU_MODE_NAMES[key]}｜{row['count']}场",
                          f"参团 {_percent(row['avg_kp'])}（{row['kp_samples']}场） · KDA {_number(row['avg_kda'])}",
                          f"伤害占比 {_percent(row['avg_damage_share'])} · 承伤 {_percent(row['avg_taken_share'])} · 经济 {_percent(row['avg_gold_share'])}",
                          f"场均对英雄伤害 {_number(row['avg_damage'])} · 物理/魔法/真实 {_number(row['avg_physical'])}/{_number(row['avg_magic'])}/{_number(row['avg_true_damage'])}"])
    elif view == "match":
        row = payload["view_match"]
        lines.extend([f"#{payload.get('view_match_index')}｜{row['queue']}｜{_result(row)}",
                      f"{row['champion']} · KDA {_kda(row)} · {row['game_time'] or '时间未知'}",
                      f"伤害 {_number(row.get('damage'))} · 承伤 {_number(row.get('damage_taken'))} · 经济 {_number(row.get('gold'))}",
                      f"物理/魔法/真实 {_number(row.get('physical'))}/{_number(row.get('magic'))}/{_number(row.get('true_damage'))}",
                      f"参团 {_percent(row.get('kp'))} · 伤害占比 {_percent(row.get('damage_share'))}",
                      "装备ID：" + (" / ".join(str(v) for v in row.get("items", []) if v) or "暂无"),
                      "技能ID：" + (" / ".join(str(v) for v in row.get("spells", []) if v) or "暂无"),
                      "符文ID：" + (" / ".join(str(v) for v in row.get("runes", []) if v) or "暂无"),
                      "对局参赛英雄（不含其他玩家身份）"])
        for peer in row.get("participants") or []:
            lines.append(f"队伍{_number(peer.get('team'))}｜{peer['champion']}{'（目标）' if peer.get('target') else ''}｜{_kda(peer)} · 伤害 {_number(peer.get('damage'))}")
    if view not in ("overview", "ranked", "match") and not rows:
        lines.append("当前范围暂无有效对局")
    return "\n".join(lines)


def battle_meta(payload: Mapping[str, Any], *, delivery_fallback: str = "", canonical: bool = False) -> Dict[str, Any]:
    rows = payload.get("view_rows" if canonical else "recent_matches")
    return {
        **({"mode": payload.get("view_mode") or None} if canonical else {}),
        **({"battle_query_version": BATTLE_QUERY_VERSION} if payload.get("battle_query_version") == BATTLE_QUERY_VERSION else {}),
        **({"battle_context": payload["battle_context"]} if isinstance(payload.get("battle_context"), str) else {}),
        **({"view": payload["view"]} if isinstance(payload.get("view"), str) else {}),
        "source": str(payload.get("source") or ""),
        "stale": bool(payload.get("is_stale") or str(payload.get("source") or "") == "snapshot"),
        "updated_at": str(payload.get("snapshot_updated_at") or ""),
        "cache_expires_in": int(payload.get("cache_expires_in") or 0),
        "count": len(rows) if isinstance(rows, list) else 0,
        "player": {
            "name": str(payload.get("name") or ""),
            "region": str(payload.get("region") or ""),
            "rank": str(payload.get("rank") or ""),
        },
        "delivery_fallback": str(delivery_fallback or ""),
    }
