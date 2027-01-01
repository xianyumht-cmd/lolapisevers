import unicodedata
from collections import Counter
from typing import Any, Dict, List

from services.lol_static import (
    POSITION_NAMES,
    REGION_CODE_NAMES,
    RANK_QUEUE_NAMES,
    SPELL_NAMES,
    format_last_game_activity,
    last_game_timestamp_ms,
    get_static_lol_data,
    queue_display,
    rank_display,
    resolve_region_display,
)
from utils.convert import safe_int
from utils.time_utils import format_ts_ms


class BattleIdentityError(RuntimeError):
    status_code = 409
    detail = "战绩身份校验失败，请确认完整玩家ID及大区"

    def __init__(self) -> None:
        super().__init__(self.detail)


class BattleAccessError(RuntimeError):
    status_code = 403
    detail = "该玩家战绩不可公开查询"

    def __init__(self) -> None:
        super().__init__(self.detail)


def _identity_text(value: Any) -> str:
    return unicodedata.normalize("NFC", str(value or "").strip()).casefold()


def validate_battle_identity(name: str, region: str, basic: Any) -> Dict[str, Any]:
    """Verify identity in data already returned by the upstream provider.

    Privacy metadata is not a documented result-code contract. Do not invent
    an additional live-query denial from an unverified enum. Upstream access
    decisions and applicable data-use restrictions remain authoritative.
    """
    if not isinstance(basic, dict) or name.count("#") != 1:
        raise BattleIdentityError()
    requested_name, requested_tag = name.split("#", 1)
    if not requested_name.strip() or not requested_tag.strip():
        raise BattleIdentityError()
    if not isinstance(basic.get("gameName"), str) or not isinstance(basic.get("tagLine"), str):
        raise BattleIdentityError()
    if (_identity_text(requested_name) != _identity_text(basic.get("gameName"))
            or _identity_text(requested_tag) != _identity_text(basic.get("tagLine"))):
        raise BattleIdentityError()
    resolved = basic.get("_resolved_puuid")
    server = basic.get("_resolved_server_id")
    if (not isinstance(resolved, str) or not resolved.strip()
            or resolved != basic.get("puuid") or not isinstance(server, str) or not server.strip()):
        raise BattleIdentityError()
    if region and _identity_text(region) not in {
        _identity_text(server), _identity_text(REGION_CODE_NAMES.get(server, server))
    }:
        raise BattleIdentityError()
    return basic


def verified_match_player(game: Any, target_puuid: str) -> Dict[str, Any]:
    if not isinstance(game, dict) or not target_puuid:
        raise BattleIdentityError()
    participants = game.get("participants")
    if not isinstance(participants, list):
        raise BattleIdentityError()
    matches = [p for p in participants if isinstance(p, dict) and p.get("puuid") == target_puuid]
    if len(matches) != 1:
        raise BattleIdentityError()
    return matches[0]


MatchRiotIds = dict[tuple[str, str], tuple[str, ...]]


def battle_riot_id(game_name: Any, tagline: Any) -> str:
    """Compose only display fields provided by the authorized match response."""
    if not isinstance(game_name, str) or not isinstance(tagline, str):
        return ""
    if len(game_name) + len(tagline) >= 128 or "#" in game_name or "#" in tagline:
        return ""
    if any(unicodedata.category(ch) in {"Cc", "Cs", "Zl", "Zp"}
           or unicodedata.bidirectional(ch) in {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}
           for ch in game_name + tagline):
        return ""
    name, tag = game_name.strip(), tagline.strip()
    if not name.strip("*＊") or not tag.strip("*＊"):
        return ""
    return f"{name}#{tag}"


def build_cross_pretty(
    name: str,
    region: str,
    basic: Any,
    rank: Any,
    history: Any,
    errors: List[Dict[str, Any]],
    cache=None,
    logger=None,
    *,
    match_riot_ids: MatchRiotIds | None = None,
) -> Dict[str, Any]:
    basic_obj = basic if isinstance(basic, dict) else {}
    rank_obj = rank if isinstance(rank, dict) else {}
    history_list = history if isinstance(history, list) else []
    validate_battle_identity(name, region, basic_obj)
    target_puuid = basic_obj["puuid"]
    if not isinstance(history, list):
        raise BattleIdentityError()
    for game in history_list:
        verified_match_player(game, target_puuid)
    # Localization is decorative: never block the critical path on CDN data.
    cached_static = cache.get("lol_static_zh_cn") if cache is not None else None
    static_data = cached_static if isinstance(cached_static, dict) else {"spells": SPELL_NAMES}

    recent_matches: List[Dict[str, Any]] = []
    for item in history_list[:10]:
        player = verified_match_player(item, target_puuid)
        stats = player.get("stats") if isinstance(player.get("stats"), dict) else {}
        kills = safe_int(player.get("kills", stats.get("kills", 0)))
        deaths = safe_int(player.get("deaths", stats.get("deaths", 0)))
        assists = safe_int(player.get("assists", stats.get("assists", 0)))
        champion_id = player.get("championID", player.get("championId", stats.get("championId")))
        champion_raw = player.get("championName") or player.get("champion") or champion_id or ""
        champion_name = (
            static_data.get("champions", {}).get(str(champion_id))
            or static_data.get("champions", {}).get(str(champion_raw))
            or str(champion_raw)
        )
        item_ids = [safe_int(player.get(f"item{i}", 0)) for i in range(7)]
        item_names = [static_data.get("items", {}).get(str(item_id), str(item_id)) for item_id in item_ids if item_id]
        spell_ids = [safe_int(player.get("spell1Id", 0)), safe_int(player.get("spell2Id", 0))]
        spell_names = [static_data.get("spells", {}).get(str(spell_id), str(spell_id)) for spell_id in spell_ids if spell_id]
        perks = player.get("perks") if isinstance(player.get("perks"), dict) else {}
        styles = perks.get("styles") if isinstance(perks.get("styles"), list) else []
        primary_style = styles[0] if styles and isinstance(styles[0], dict) else {}
        sub_style = styles[1] if len(styles) > 1 and isinstance(styles[1], dict) else {}
        primary_runes = primary_style.get("selections") if isinstance(primary_style.get("selections"), list) else []
        main_rune_id = primary_runes[0].get("perk") if primary_runes and isinstance(primary_runes[0], dict) else None
        rune_names = [
            static_data.get("runes", {}).get(str(primary_style.get("style")), str(primary_style.get("style") or "")),
            static_data.get("runes", {}).get(str(main_rune_id), str(main_rune_id or "")),
            static_data.get("runes", {}).get(str(sub_style.get("style")), str(sub_style.get("style") or "")),
        ]
        rune_names = [r for r in rune_names if r]
        queue_id = item.get("queueId", item.get("queueType", item.get("gameMode", "")))
        position_raw = str(player.get("individualPosition") or player.get("lane") or "")
        teams = item.get("teams") if isinstance(item.get("teams"), list) else []
        team_obj: Dict[str, Any] = {}
        for team in teams:
            if isinstance(team, dict) and team.get("teamId") == player.get("teamId"):
                team_obj = team
                break
        objectives = team_obj.get("objectives") if isinstance(team_obj.get("objectives"), dict) else {}
        objective_summary = {
            key: safe_int((objectives.get(key) or {}).get("kills", 0)) if isinstance(objectives.get(key), dict) else 0
            for key in ("tower", "dragon", "baron", "riftHerald", "horde", "inhibitor")
        }
        recent_matches.append(
            {
                "match_id": item.get("gameId"),
                "game_time": format_ts_ms(item.get("gameCreation")),
                "champion": champion_name,
                "champion_raw": champion_raw,
                "champion_id": safe_int(champion_id, 0),
                "kills": kills,
                "deaths": deaths,
                "assists": assists,
                "kda": round((kills + assists) / max(deaths, 1), 2),
                "win": bool(player.get("win", stats.get("win", False))),
                "duration": safe_int(item.get("gameDuration", 0)),
                "queue": queue_display(queue_id),
                "queue_id": queue_id,
                "mode": item.get("gameMode") or "",
                "platform_id": item.get("platformId") or "",
                "position": POSITION_NAMES.get(position_raw.upper(), position_raw),
                "champ_level": safe_int(player.get("champLevel", 0)),
                "gold": safe_int(player.get("goldEarned", 0)),
                "gold_spent": safe_int(player.get("goldSpent", 0)),
                "cs": safe_int(player.get("totalMinionsKilled", 0)),
                "jungle_cs": safe_int(player.get("neutralMinionsKilled", 0)),
                "damage": safe_int(player.get("totalDamageDealtToChampions", 0)),
                "damage_taken": safe_int(player.get("totalDamageTaken", 0)),
                "damage_mitigated": safe_int(player.get("damageSelfMitigated", 0)),
                "objective_damage": safe_int(player.get("damageDealtToObjectives", 0)),
                "turret_damage": safe_int(player.get("damageDealtToTurrets", 0)),
                "vision_score": safe_int(player.get("visionScore", 0)),
                "control_wards": safe_int(player.get("detectorWardsPlaced", 0)),
                "items": item_names,
                "item_ids": item_ids,
                "spells": spell_names,
                "spell_ids": spell_ids,
                "runes": rune_names,
                "multi_kills": {
                    "double": safe_int(player.get("doubleKills", 0)),
                    "triple": safe_int(player.get("tripleKills", 0)),
                    "quadra": safe_int(player.get("quadraKills", 0)),
                    "penta": safe_int(player.get("pentaKills", 0)),
                },
                "first_blood": bool(player.get("firstBloodKill", False)),
                "first_tower": bool(player.get("firstTowerKill", False)),
                "dragon_kills": safe_int(player.get("dragonKills", 0)),
                "baron_kills": safe_int(player.get("baronKills", 0)),
                "team_objectives": objective_summary,
            }
        )
    wins = sum(1 for m in recent_matches if m.get("win"))
    total = len(recent_matches)
    winrate = round((wins / total) * 100, 2) if total else 0.0
    avg_kda = round(sum(m["kda"] for m in recent_matches) / total, 2) if total else 0.0
    rank_text = ""
    queues = rank_obj.get("queues") if isinstance(rank_obj.get("queues"), list) else []
    ranked_queues: List[Dict[str, Any]] = []
    for queue_type in ("RANKED_SOLO_5x5", "RANKED_FLEX_SR"):
        for q in queues:
            if isinstance(q, dict) and q.get("queueType") == queue_type:
                text = rank_display(q)
                ranked_queues.append(
                    {
                        "queue_type": q.get("queueType"),
                        "queue_name": RANK_QUEUE_NAMES.get(str(q.get("queueType") or ""), str(q.get("queueType") or "")),
                        "rank": text or "未定级",
                        "wins": safe_int(q.get("wins", 0)),
                        "losses": safe_int(q.get("losses", 0)),
                    }
                )
                if queue_type == "RANKED_SOLO_5x5" and text:
                    rank_text = text
                break
    if not rank_text and ranked_queues:
        rank_text = ranked_queues[0].get("rank") or ""
    display_name = basic_obj.get("name") or basic_obj.get("displayName") or name
    return {
        "name": display_name,
        "region": resolve_region_display(region or basic_obj["_resolved_server_id"], basic_obj, history_list),
        "level": safe_int(basic_obj.get("level", 0)),
        "profile_icon": safe_int(basic_obj.get("profileIconId", 0)),
        "rank": rank_text,
        "ranked_queues": ranked_queues,
        "last_online_time": format_last_game_activity(last_game_timestamp_ms(basic_obj)),
        "last_game_time_ms": last_game_timestamp_ms(basic_obj),
        "battle_v2": build_battle_v2(
            basic_obj, rank_obj, history_list, static_data, match_riot_ids=match_riot_ids,
        ),
        "winrate_recent": f"{winrate}%",
        "avg_kda_recent": avg_kda,
        "recent_matches": recent_matches,
        "errors": errors,
        "raw_ok": basic is not None or history is not None or rank is not None,
        "history_available": isinstance(history, list),
    }


# V2 is independent of the legacy ten-row projection and uses explicit
# missing values. Derive statistics locally from verified match membership;
# do not assume the undocumented upstream statistics denominators.
_BDU_QUEUES = {2400: "hextech", 4: "solo", 420: "solo", 440: "flex",
               65: "aram", 100: "aram", 450: "aram", 1700: "arena", 1750: "arena"}
BDU_MODE_NAMES = {"hextech": "海克斯乱斗", "solo": "单双排", "flex": "灵活组排",
                  "aram": "极地大乱斗", "arena": "斗魂竞技场", "other": "其他模式"}
_BDU_METRICS = {
    "kills": "kills", "deaths": "deaths", "assists": "assists",
    "damage": "totalDamageDealtToChampions", "damage_taken": "totalDamageTaken",
    "gold": "goldEarned", "cs": "totalMinionsKilled", "jungle_cs": "neutralMinionsKilled",
    "vision": "visionScore", "physical": "physicalDamageDealtToChampions",
    "magic": "magicDamageDealtToChampions", "true_damage": "trueDamageDealtToChampions",
    "mitigated": "damageSelfMitigated", "objective_damage": "damageDealtToObjectives",
    "turret_damage": "damageDealtToTurrets", "control_wards": "detectorWardsPlaced",
    "double": "doubleKills", "triple": "tripleKills", "quadra": "quadraKills",
    "penta": "pentaKills", "largest_multi": "largestMultiKill",
    "placement": "subteamPlacement",
}


def _nonnegative(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _bounded_label(value: Any, limit: int = 100) -> str:
    return str(value or "").strip()[:limit]


def _metric(row: Dict[str, Any], field: str) -> int | None:
    stats = row.get("stats") if isinstance(row.get("stats"), dict) else {}
    return _nonnegative(row.get(field, stats.get(field)))


def _mean(rows: List[Dict[str, Any]], key: str) -> tuple[float | None, int]:
    values = [row[key] for row in rows if type(row.get(key)) in (int, float)]
    return (round(sum(values) / len(values), 2), len(values)) if values else (None, 0)


def battle_summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    wins = sum(row.get("win") is True for row in rows)
    losses = sum(row.get("win") is False for row in rows)
    known = wins + losses
    result = {"count": len(rows), "wins": wins, "losses": losses,
              "unknown": len(rows) - known,
              "winrate": round(wins / known * 100, 1) if known else None}
    for key in ("kda", "kills", "kp", "damage", "damage_taken", "gold",
                "damage_share", "taken_share", "gold_share", "physical", "magic", "true_damage"):
        avg, count = _mean(rows, key)
        result["avg_" + key] = avg
        result[key + "_samples"] = count
    streak = 0
    if rows and type(rows[0].get("win")) is bool:
        first = rows[0]["win"]
        for row in rows:
            if row.get("win") is not first:
                break
            streak += 1
        if first is False:
            streak = -streak
    result["streak"] = streak
    result["streak_bounded"] = bool(rows) and abs(streak) == len(rows)
    return result


def _team_share(participants: List[Dict[str, Any]], player: Dict[str, Any],
                field: str) -> float | None:
    values = [_metric(p, field) for p in participants]
    own = _metric(player, field)
    if not values or own is None or any(v is None for v in values):
        return None
    total = sum(values)
    return round(100 * own / total, 2) if total > 0 else None


def _normalize_bdu_match(item: Dict[str, Any], player: Dict[str, Any],
                         static_data: Dict[str, Any], match_riot_ids: MatchRiotIds | None) -> Dict[str, Any]:
    queue_id = _nonnegative(item.get("queueId"))
    mode = _BDU_QUEUES.get(queue_id, "other")
    if item.get("gameMode") == "CHERRY":
        mode = "arena"
    game_id = item.get("gameId")
    platform = _bounded_label(item.get("platformId"), 32)
    if not platform or type(game_id) not in (int, str) or not str(game_id).strip():
        raise BattleIdentityError()
    raw_champion = _bounded_label(player.get("championName") or player.get("championID"))
    champion_id = _metric(player, "championID")
    if champion_id is None:
        champion_id = _metric(player, "championId")
    champion = _bounded_label(static_data.get("champions", {}).get(str(champion_id))
                              or static_data.get("champions", {}).get(raw_champion)
                              or raw_champion)
    row = {key: _metric(player, field) for key, field in _BDU_METRICS.items()}
    stamp = (last_game_timestamp_ms({"lastGameDate": item.get("gameEndTimestamp")})
             or last_game_timestamp_ms({"lastGameDate": item.get("gameCreation")}))
    row.update(match_id=str(game_id), platform_id=platform,
               game_time_ms=stamp, game_time=format_last_game_activity(stamp),
               queue_id=queue_id, mode=mode, queue=BDU_MODE_NAMES.get(mode) if mode != "other"
               else queue_display(queue_id) or "未知模式",
               champion=champion or "未知英雄", champion_id=champion_id,
               duration=_nonnegative(item.get("gameDuration")),
               win=player.get("win") if type(player.get("win")) is bool and mode != "arena" else None,
               items=[_metric(player, f"item{i}") for i in range(7)],
               spells=[_metric(player, f"spell{i}Id") for i in (1, 2)])
    perks = player.get("perks") if isinstance(player.get("perks"), dict) else {}
    styles = perks.get("styles") if isinstance(perks.get("styles"), list) else []
    row["runes"] = [
        _nonnegative(selection.get("perk"))
        for style in styles[:2] if isinstance(style, dict)
        for selection in (style.get("selections") or [])[:6] if isinstance(selection, dict)
    ]
    k, d, a = (row[key] for key in ("kills", "deaths", "assists"))
    row["kda"] = round((k + a) / max(d, 1), 2) if None not in (k, d, a) else None
    position = str(player.get("individualPosition") or "").upper()
    if position in ("", "INVALID", "NONE"):
        position = str(player.get("lane") or "").upper()
    row["position"] = POSITION_NAMES.get(position) if mode in {"solo", "flex"} else None
    if mode in {"hextech", "aram", "arena"}:
        row["vision"] = None
    if mode == "arena":
        row["cs"] = row["jungle_cs"] = None
    members = [p for p in item["participants"] if isinstance(p, dict)]
    team_id = player.get("teamId")
    team = [p for p in members if p.get("teamId") == team_id] if team_id is not None else []
    # For known ordinary two-team modes only. Incomplete/multi-team samples
    # cannot produce an honest denominator or ranking.
    ordinary_team = mode in {"solo", "flex", "hextech", "aram"} and len(team) == 5
    row.update(kp=None, damage_share=None, taken_share=None, gold_share=None, damage_rank=None)
    if ordinary_team:
        team_kills = [_metric(p, "kills") for p in team]
        if None not in team_kills and k is not None and a is not None and sum(team_kills) > 0:
            kp = 100 * (k + a) / sum(team_kills)
            row["kp"] = round(kp, 2) if kp <= 100 else None
        row["damage_share"] = _team_share(team, player, "totalDamageDealtToChampions")
        row["taken_share"] = _team_share(team, player, "totalDamageTaken")
        row["gold_share"] = _team_share(team, player, "goldEarned")
        damage = [_metric(p, "totalDamageDealtToChampions") for p in team]
        if row["damage"] is not None and None not in damage:
            row["damage_rank"] = 1 + sum(v > row["damage"] for v in damage)
    # The migrated /api report pre-computes these shares for the queried
    # player even though it no longer returns every teammate's raw stats.
    # Use them only for ordinary two-team modes; Arena/unknown modes must stay
    # missing rather than inheriting a different denominator.
    if mode in {"solo", "flex", "hextech", "aram"}:
        if row["kp"] is None and type(player.get("killParticipation")) in (int, float) \
                and 0 <= player.get("killParticipation") <= 100:
            row["kp"] = round(float(player["killParticipation"]), 2)
        if row["damage_share"] is None and type(player.get("damageShare")) in (int, float) \
                and 0 <= player.get("damageShare") <= 100:
            row["damage_share"] = round(float(player["damageShare"]), 2)
        if row["gold_share"] is None and type(player.get("goldShare")) in (int, float) \
                and 0 <= player.get("goldShare") <= 100:
            row["gold_share"] = round(float(player["goldShare"]), 2)
    # Keep the shared model safe for JSON delivery and snapshot persistence.
    # The image projection carries only display IDs, in this same roster order.
    roster = members[:24]
    if match_riot_ids is not None:
        labels = tuple(battle_riot_id(p.get("riotIdGameName"), p.get("riotIdTagline"))
                       if p is not player else "" for p in roster)
        if any(labels):
            match_riot_ids[(platform, row["match_id"])] = labels
    row["participants"] = [
        {"champion": _bounded_label(static_data.get("champions", {}).get(
             str(p.get("championID", p.get("championId")))) or p.get("championName")) or "未知英雄",
         "target": p is player,
         "team": _nonnegative(p.get("playerSubteamId") if mode == "arena" else p.get("teamId")),
         "kills": _metric(p, "kills"), "deaths": _metric(p, "deaths"), "assists": _metric(p, "assists"),
         "damage": _metric(p, "totalDamageDealtToChampions"),
         "damage_taken": _metric(p, "totalDamageTaken"), "gold": _metric(p, "goldEarned")}
        for p in roster
    ]
    return row


def build_battle_v2(basic: Dict[str, Any], ranked: Dict[str, Any],
                    history: List[Dict[str, Any]], static_data: Dict[str, Any], *,
                    match_riot_ids: MatchRiotIds | None = None) -> Dict[str, Any]:
    rows = [_normalize_bdu_match(item, verified_match_player(item, basic["puuid"]), static_data, match_riot_ids)
            for item in history[:15]]
    seen = set()
    for row in rows:
        key = (row["platform_id"], row["match_id"])
        if key in seen:
            raise BattleIdentityError()
        seen.add(key)
    rows.sort(key=lambda row: row.get("game_time_ms") or 0, reverse=True)
    summary = battle_summary(rows)
    modes = {}
    for mode in BDU_MODE_NAMES:
        selected = [row for row in rows if row["mode"] == mode]
        if selected:
            modes[mode] = battle_summary(selected)
    ranks = []
    for q in ranked.get("queues") or []:
        if not isinstance(q, dict) or q.get("queueType") not in ("RANKED_SOLO_5x5", "RANKED_FLEX_SR"):
            continue
        highest = {"tier": q.get("highestTier"), "rank": q.get("highestRank")}
        previous = {"tier": q.get("previousSeasonEndTier"), "rank": q.get("previousSeasonEndRank")}
        ranks.append({"queue": RANK_QUEUE_NAMES.get(q["queueType"], q["queueType"]),
                      "current": rank_display(q) or "未定级/暂无数据",
                      "highest": rank_display(highest) or None,
                      "previous": rank_display(previous) or None,
                      "wins": _nonnegative(q.get("wins")),
                      "losses": _nonnegative(q.get("losses")) or None})
    return {"version": 2, "rows": rows, "summary": summary, "modes": modes, "ranked": ranks}
