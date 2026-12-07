import hashlib
import io
import json
import logging
from services.service_quality import measured
from typing import Any, Dict, List, Optional

from fastapi.responses import Response

from cache import TTLCache
from core.context import AppContext
from renderers.cross_svg import build_cross_svg_response
from renderers.query_text_card import build_query_text_card_response
from services.battle_delivery import battle_source_label, format_battle_time_text
from services.cross_formatter import BDU_MODE_NAMES
from services.lol_static import format_last_game_activity
from renderers.image_utils import (
    encode_png_limited,
    fit_text,
    image_footer_left,
    image_footer_right,
    load_image_font,
    prefetch_image_urls,
)
from utils.convert import safe_int
from utils.time_utils import format_duration

logger = logging.getLogger("LOLDataSystem")

CDRAGON_BASE = "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1"
GTIMG_BASE = "https://game.gtimg.cn/images/lol/act/img"
BATTLE_IMAGE_RENDERER_VERSION = "2"
_BATTLE_IMAGE_CACHE = TTLCache(ttl_seconds=120, max_size=128)
_BATTLE_VISIBLE_FIELDS = (
    "name",
    "region",
    "level",
    "rank",
    "last_online_time",
    "winrate_recent",
    "avg_kda_recent",
    "is_stale",
    "profile_icon",
    "ranked_queues",
    "recent_matches",
)


def _battle_image_cache_key(payload: Dict[str, Any]) -> str:
    projection = {field: payload.get(field) for field in _BATTLE_VISIBLE_FIELDS}
    projection["renderer_version"] = BATTLE_IMAGE_RENDERER_VERSION
    projection["footer_left"] = image_footer_left()
    projection["footer_right"] = image_footer_right()
    raw = json.dumps(
        projection,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return "battle-image:" + hashlib.sha256(raw).hexdigest()


def _profile_icon_url(profile_icon_id: Any) -> str:
    icon_id = safe_int(profile_icon_id, 0)
    return f"{GTIMG_BASE}/profileicon/{icon_id}.png" if icon_id else ""


def _champion_icon_url(champion_id: Any) -> str:
    icon_id = safe_int(champion_id, 0)
    return f"{CDRAGON_BASE}/champion-icons/{icon_id}.png" if icon_id else ""


def _item_icon_url(item_id: Any) -> str:
    icon_id = safe_int(item_id, 0)
    return f"{GTIMG_BASE}/item/{icon_id}.png" if icon_id else ""


@measured("render", image=True)
def build_cross_image_response(ctx: AppContext, payload: Dict[str, Any]) -> Response:
    cache_key = _battle_image_cache_key(payload)
    cached = _BATTLE_IMAGE_CACHE.get(cache_key)
    if isinstance(cached, bytes) and cached:
        return Response(
            content=cached,
            media_type="image/png",
            headers={
                "X-Image-Bytes": str(len(cached)),
                "X-Image-Cache": "hit",
                "X-Image-Assets": "complete",
                "Cache-Control": "no-store",
            },
        )

    try:
        from PIL import Image, ImageDraw, ImageOps

        rows = payload.get("recent_matches") if isinstance(payload.get("recent_matches"), list) else []
        rows = [row for row in rows[:10] if isinstance(row, dict)]
        ranked_queues = payload.get("ranked_queues") if isinstance(payload.get("ranked_queues"), list) else []
        ranked_queues = [row for row in ranked_queues[:2] if isinstance(row, dict)]
        name_text = str(payload.get("name") or "-")
        region_text = str(payload.get("region") or "未指定")
        level_text = str(payload.get("level") if payload.get("level") is not None else "-")
        rank_text = str(payload.get("rank") or "未定级")
        last_online = str(payload.get("last_online_time") or "未知")
        winrate = str(payload.get("winrate_recent") or "未知")
        avg_kda = payload.get("avg_kda_recent")
        avg_kda_text = f"{avg_kda:.2f}" if isinstance(avg_kda, (int, float)) else "未知"
        source_text = "历史快照" if payload.get("is_stale") else "实时数据"

        width = 980
        outer = 22
        header_height = 176
        section_height = 54
        row_height = 94
        row_gap = 8
        footer_height = 54
        row_count = max(len(rows), 1)
        height = (
            outer
            + header_height
            + 14
            + section_height
            + row_count * row_height
            + max(row_count - 1, 0) * row_gap
            + footer_height
            + outer
        )

        bg = (13, 17, 30)
        panel = (24, 30, 49)
        panel_soft = (28, 36, 58)
        text = (240, 244, 251)
        muted = (156, 168, 188)
        cyan = (69, 207, 224)
        green = (52, 211, 153)
        red = (248, 113, 113)
        gold = (245, 192, 84)
        line = (47, 58, 82)

        image = Image.new("RGB", (width, height), bg)
        draw = ImageDraw.Draw(image)
        title_font = load_image_font(29, bold=True)
        heading_font = load_image_font(18, bold=True)
        result_font = load_image_font(17, bold=True)
        body_font = load_image_font(15)
        body_bold_font = load_image_font(15, bold=True)
        small_font = load_image_font(13)
        tiny_font = load_image_font(11)
        kda_font = load_image_font(19, bold=True)

        profile_url = _profile_icon_url(payload.get("profile_icon"))
        asset_urls: List[str] = [profile_url] if profile_url else []
        for match in rows:
            champion_url = _champion_icon_url(match.get("champion_id"))
            if champion_url:
                asset_urls.append(champion_url)
            for item_id in [x for x in (match.get("item_ids") or []) if safe_int(x, 0)][:6]:
                item_url = _item_icon_url(item_id)
                if item_url:
                    asset_urls.append(item_url)
        asset_cache = getattr(ctx, "image_asset_cache", getattr(ctx, "aram_augment_cache", None))
        assets = prefetch_image_urls(asset_cache, asset_urls, timeout=3.5, max_workers=8, max_assets=72)
        expected_asset_urls = {url for url in asset_urls if url}
        assets_complete = all(url in assets for url in expected_asset_urls)

        def paste_icon(
            url: str,
            x: int,
            y: int,
            size: int,
            *,
            radius: int = 7,
            border: Optional[tuple] = None,
            placeholder: str = "",
        ) -> None:
            icon_bytes = assets.get(url)
            if icon_bytes:
                try:
                    icon = Image.open(io.BytesIO(icon_bytes)).convert("RGBA")
                    icon = ImageOps.fit(icon, (size, size), method=Image.Resampling.LANCZOS)
                    mask = Image.new("L", (size, size), 0)
                    mask_draw = ImageDraw.Draw(mask)
                    mask_draw.rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
                    image.paste(icon, (x, y), mask)
                except Exception:
                    icon_bytes = None
            if not icon_bytes:
                draw.rounded_rectangle((x, y, x + size, y + size), radius=radius, fill=(41, 51, 76))
                if placeholder:
                    draw.text(
                        (x + size // 2, y + size // 2),
                        placeholder[:1],
                        fill=muted,
                        font=heading_font,
                        anchor="mm",
                    )
            if border:
                draw.rounded_rectangle((x, y, x + size, y + size), radius=radius, outline=border, width=2)

        def pill(x: int, y: int, value: str, fill: tuple, foreground: tuple = text, width_hint: int = 0) -> int:
            try:
                box = draw.textbbox((0, 0), value, font=small_font)
                measured = box[2] - box[0]
            except Exception:
                measured = len(value) * 13
            pill_width = max(width_hint, measured + 22)
            draw.rounded_rectangle((x, y, x + pill_width, y + 26), radius=13, fill=fill)
            draw.text((x + pill_width // 2, y + 13), value, fill=foreground, font=small_font, anchor="mm")
            return pill_width

        draw.rounded_rectangle(
            (outer, outer, width - outer, outer + header_height),
            radius=16,
            fill=panel,
            outline=line,
            width=1,
        )
        avatar_x = outer + 22
        avatar_y = outer + 26
        paste_icon(profile_url, avatar_x, avatar_y, 88, radius=12, border=cyan, placeholder=name_text)
        draw.rounded_rectangle((avatar_x + 54, avatar_y + 68, avatar_x + 92, avatar_y + 94), radius=12, fill=(13, 150, 139))
        draw.text((avatar_x + 73, avatar_y + 81), f"Lv{level_text}", fill=text, font=tiny_font, anchor="mm")

        name_x = avatar_x + 112
        draw.text((name_x, outer + 28), fit_text(draw, name_text, title_font, 400), fill=text, font=title_font)
        draw.text((name_x, outer + 70), fit_text(draw, region_text, body_font, 400), fill=muted, font=body_font)
        draw.text((name_x, outer + 98), fit_text(draw, f"当前段位：{rank_text}", small_font, 400), fill=(197, 207, 224), font=small_font)
        pill_x = name_x
        pill_x += pill(pill_x, outer + 126, f"近10场 {winrate}", (31, 85, 83), green) + 8
        pill_x += pill(pill_x, outer + 126, f"平均KDA {avg_kda_text}", (42, 63, 94), cyan) + 8
        pill(pill_x, outer + 126, source_text, (57, 48, 79), gold)

        card_w = 176
        card_h = 88
        rank_start_x = width - outer - 22 - card_w * 2 - 12
        queue_defaults = [
            {"queue_name": "单双排", "rank": rank_text, "wins": 0, "losses": 0},
            {"queue_name": "灵活组排", "rank": "未定级", "wins": 0, "losses": 0},
        ]
        display_queues = ranked_queues + queue_defaults[len(ranked_queues):]
        for idx, queue in enumerate(display_queues[:2]):
            x = rank_start_x + idx * (card_w + 12)
            y = outer + 42
            draw.rounded_rectangle((x, y, x + card_w, y + card_h), radius=12, fill=panel_soft, outline=(55, 68, 95))
            draw.text((x + 14, y + 14), str(queue.get("queue_name") or "排位"), fill=muted, font=small_font)
            draw.text((x + 14, y + 40), fit_text(draw, queue.get("rank") or "未定级", body_bold_font, card_w - 28), fill=text, font=body_bold_font)
            wins = safe_int(queue.get("wins"), 0)
            losses = safe_int(queue.get("losses"), 0)
            draw.text((x + 14, y + 66), f"{wins}胜  {losses}负", fill=cyan, font=tiny_font)

        section_y = outer + header_height + 14
        draw.rounded_rectangle((outer, section_y, width - outer, section_y + section_height), radius=13, fill=panel)
        draw.text((outer + 20, section_y + 17), "近期战绩", fill=text, font=heading_font)
        draw.text((outer + 122, section_y + 19), f"最近{len(rows)}场 · 最后对局 {last_online}", fill=muted, font=small_font)

        rows_y = section_y + section_height
        if not rows:
            draw.rounded_rectangle((outer, rows_y, width - outer, rows_y + row_height), radius=13, fill=panel, outline=line)
            draw.text((width // 2, rows_y + row_height // 2), "暂无可用战绩数据", fill=muted, font=heading_font, anchor="mm")
        for index, match in enumerate(rows):
            y = rows_y + index * (row_height + row_gap)
            win = bool(match.get("win"))
            accent = green if win else red
            card_fill = (27, 55, 55) if win else (62, 42, 49)
            draw.rounded_rectangle((outer, y, width - outer, y + row_height), radius=13, fill=card_fill, outline=accent, width=1)
            draw.rounded_rectangle((outer, y, outer + 6, y + row_height), radius=3, fill=accent)

            champion = str(match.get("champion") or "-")
            champion_url = _champion_icon_url(match.get("champion_id"))
            paste_icon(champion_url, outer + 18, y + 17, 60, radius=10, border=(91, 105, 130), placeholder=champion)
            champ_level = safe_int(match.get("champ_level"), 0)
            if champ_level:
                draw.ellipse((outer + 60, y + 59, outer + 82, y + 81), fill=(10, 14, 25))
                draw.text((outer + 71, y + 70), str(champ_level), fill=text, font=tiny_font, anchor="mm")

            info_x = outer + 92
            result_text = "胜利" if win else "失败"
            draw.text((info_x, y + 16), result_text, fill=accent, font=result_font)
            draw.text((info_x + 48, y + 16), fit_text(draw, champion, body_bold_font, 150), fill=text, font=body_bold_font)
            queue_position = " · ".join(filter(None, [str(match.get("queue") or ""), str(match.get("position") or "")]))
            draw.text((info_x, y + 47), fit_text(draw, queue_position, small_font, 205), fill=muted, font=small_font)
            draw.text((info_x, y + 68), fit_text(draw, str(match.get("mode") or ""), tiny_font, 205), fill=(126, 140, 163), font=tiny_font)

            kills = safe_int(match.get("kills"), 0)
            deaths = safe_int(match.get("deaths"), 0)
            assists = safe_int(match.get("assists"), 0)
            kda = match.get("kda")
            kda_text = f"{kda:.2f}" if isinstance(kda, (int, float)) else "-"
            kda_x = outer + 310
            draw.text((kda_x, y + 20), f"{kills} / {deaths} / {assists}", fill=text, font=kda_font)
            draw.text((kda_x, y + 55), f"KDA {kda_text}", fill=cyan, font=small_font)

            stat_x = outer + 458
            damage = safe_int(match.get("damage"), 0)
            gold_value = safe_int(match.get("gold"), 0)
            cs_value = safe_int(match.get("cs"), 0) + safe_int(match.get("jungle_cs"), 0)
            vision = safe_int(match.get("vision_score"), 0)
            draw.text((stat_x, y + 18), f"伤害 {damage:,}", fill=text, font=small_font)
            draw.text((stat_x, y + 40), f"金币 {gold_value:,}", fill=muted, font=small_font)
            draw.text((stat_x, y + 62), f"补刀 {cs_value} · 视野 {vision}", fill=muted, font=tiny_font)

            items_x = outer + 602
            item_ids = [x for x in (match.get("item_ids") or []) if safe_int(x, 0)][:6]
            for item_index in range(6):
                icon_x = items_x + item_index * 30
                if item_index < len(item_ids):
                    item_url = _item_icon_url(item_ids[item_index])
                    paste_icon(item_url, icon_x, y + 18, 26, radius=5, border=(73, 86, 112))
                else:
                    draw.rounded_rectangle((icon_x, y + 18, icon_x + 26, y + 44), radius=5, fill=(38, 45, 62), outline=(62, 70, 90))
            spells = " / ".join(str(x) for x in (match.get("spells") or [])[:2])
            runes = " / ".join(str(x) for x in (match.get("runes") or [])[:2])
            lower_text = " · ".join(filter(None, [spells, runes]))
            draw.text((items_x, y + 57), fit_text(draw, lower_text, tiny_font, 184), fill=muted, font=tiny_font)

            time_x = width - outer - 18
            duration = format_duration(match.get("duration"))
            game_time = str(match.get("game_time") or "-")
            draw.text((time_x, y + 20), duration, fill=text, font=small_font, anchor="ra")
            draw.text((time_x, y + 48), fit_text(draw, game_time, tiny_font, 114), fill=muted, font=tiny_font, anchor="ra")
            draw.text((time_x, y + 69), f"#{index + 1}", fill=(119, 132, 155), font=tiny_font, anchor="ra")

        footer_y = height - footer_height - outer + 12
        draw.line((outer + 10, footer_y - 10, width - outer - 10, footer_y - 10), fill=line, width=1)
        draw.text((outer + 14, footer_y + 5), image_footer_left(), fill=muted, font=small_font)
        draw.text(
            (width - outer - 14, footer_y + 5),
            image_footer_right(),
            fill=(112, 126, 148),
            font=small_font,
            anchor="ra",
        )

        encoded = encode_png_limited(image)
        if assets_complete:
            _BATTLE_IMAGE_CACHE.set(cache_key, encoded)
        return Response(
            content=encoded,
            media_type="image/png",
            headers={
                "X-Image-Bytes": str(len(encoded)),
                "X-Image-Cache": "miss" if assets_complete else "warming",
                "X-Image-Assets": "complete" if assets_complete else "warming",
                "Cache-Control": "no-store",
            },
        )
    except Exception as exc:
        logger.warning("cross_query image png generation failed, falling back to svg: %s", exc)
        return build_cross_svg_response(payload)


# Default product is deliberately independent of remote decorative resources.
# Keep the old renderer above for the legacy direct API and compatibility tests.
_BDU_BG = (14, 20, 32)
_BDU_PANEL = (25, 37, 54)
_BDU_TEXT = (235, 242, 250)
_BDU_MUTED = (155, 175, 198)
_BDU_ACCENT = (111, 216, 237)
_BDU_GREEN = (70, 193, 151)
_BDU_RED = (199, 95, 113)


def _bdu_number(value: Any, suffix: str = "") -> str:
    return f"{value}{suffix}" if type(value) in (int, float) else "暂无"


def _bdu_kda(row: Dict[str, Any]) -> str:
    return "/".join(str(row[k]) if type(row.get(k)) is int else "-" for k in ("kills", "deaths", "assists"))


def _bdu_result(row: Dict[str, Any]) -> str:
    if row.get("mode") == "arena":
        placement = row.get("placement")
        return f"第{placement}名" if type(placement) is int and placement > 0 else "名次未知"
    return "胜利" if row.get("win") is True else "失败" if row.get("win") is False else "未知"


def _bdu_local_icon(ctx: AppContext, image: Any, url: str, x: int, y: int, size: int) -> bool:
    from PIL import Image
    cache = getattr(ctx, "image_asset_cache", None)
    if not url or cache is None:
        return False
    try:
        data = cache.get("image_asset:" + url)
        if not isinstance(data, bytes) or not data or len(data) > 2 * 1024 * 1024:
            return False
        with Image.open(io.BytesIO(data)) as source:
            if source.width * source.height > 4_000_000:
                return False
            icon = source.convert("RGB").resize((size, size), Image.Resampling.BILINEAR)
            image.paste(icon, (x, y))
        return True
    except Exception:
        return False


def _bdu_annotation_height(lines: tuple[str, ...]) -> int:
    return 24 * len(lines) + 16 if lines else 0


def _draw_bdu_annotations(draw: Any, width: int, y: int, lines: tuple[str, ...]) -> None:
    if not lines:
        return
    height = _bdu_annotation_height(lines)
    draw.rounded_rectangle((22, y, width - 22, y + height - 4), radius=10, fill=_BDU_PANEL)
    font = load_image_font(16)
    for index, line in enumerate(lines):
        draw.text((38, y + 6 + 24 * index), fit_text(draw, line, font, width - 76),
                  font=font, fill=_BDU_TEXT)


def _bdu_overview(ctx: AppContext, payload: Dict[str, Any], annotations: tuple[str, ...]) -> bytes:
    from PIL import Image, ImageDraw

    extra = _bdu_annotation_height(annotations)
    width, height = 820, 794 + extra
    image = Image.new("RGB", (width, height), _BDU_BG)
    draw = ImageDraw.Draw(image)
    fonts = {n: load_image_font(n, bold=n in (27, 36, 42)) for n in (14, 16, 18, 20, 22, 27, 36, 42)}
    def text(x, y, value, n=18, color=_BDU_TEXT, max_width=None):
        value = str(value or "")
        if max_width is not None:
            value = fit_text(draw, value, fonts[n], max_width)
        draw.text((x, y), value, font=fonts[n], fill=color)
    def panel(x1, y1, x2, y2, fill=_BDU_PANEL):
        draw.rounded_rectangle((x1, y1, x2, y2), radius=12, fill=fill)

    if not _bdu_local_icon(ctx, image, _profile_icon_url(payload.get("profile_icon")), 22, 20, 52):
        panel(22, 20, 74, 72, (43, 63, 85))
        text(34, 34, "LOL", 16, _BDU_MUTED)
    text(86, 18, payload.get("name") or "未知玩家", 27, max_width=500)
    text(86, 54, f"{payload.get('region') or '大区未知'} · Lv.{_bdu_number(payload.get('level'))}", 16, _BDU_MUTED, 470)
    text(610, 23, battle_source_label(payload), 20, _BDU_ACCENT, 180)
    stamp = format_last_game_activity(payload.get("data_updated_at_ms"))
    text(610, 54, stamp[5:] if stamp else "采集时间未知", 14, _BDU_MUTED, 185)
    panel(22, 94, 798, 206, (25, 43, 59))
    activity = format_battle_time_text(payload).splitlines()[1:]
    text(38, 106, "最后对局活动 · 北京时间", 16, _BDU_MUTED)
    relative = activity[0].partition("：")[2] if activity else "暂无"
    text(38, 130, relative, 42, _BDU_ACCENT, 720)
    text(42, 180, activity[1] if len(activity) > 1 else "暂无有效对局时间", 16, _BDU_MUTED)

    ranks = payload.get("view_ranked") or []
    for index in range(2):
        x = 22 + index * 394
        panel(x, 218, x + 382, 302)
        rank = ranks[index] if index < len(ranks) else {}
        text(x + 14, 226, rank.get("queue") or ("单双排" if index == 0 else "灵活组排"), 16, _BDU_MUTED)
        text(x + 14, 248, rank.get("current") or "暂无数据", 22, _BDU_TEXT, 354)
        text(x + 14, 278, "最高：" + str(rank.get("highest") or "暂无"), 14, _BDU_MUTED, 354)

    rows = payload.get("view_rows") or []
    summary = payload.get("view_summary") or {}
    count = len(rows)
    mode = BDU_MODE_NAMES.get(payload.get("view_mode"), "全部模式")
    heading = ("近期详细战绩暂不可用" if payload.get("history_available") is False else
               f"近期{count}场 · {mode} · {summary.get('wins', 0)}胜{summary.get('losses', 0)}负")
    text(22, 315, heading, 20, max_width=760)
    unknown = summary.get("unknown", 0)
    if unknown:
        text(22, 343, f"{unknown}场胜负不适用或未知；胜率按已知胜负计算", 14, _BDU_MUTED)
    metrics = [("胜率", _bdu_number(summary.get("winrate"), "%"), _BDU_GREEN),
               ("场均KDA", _bdu_number(summary.get("avg_kda")), _BDU_TEXT),
               ("平均参团率", _bdu_number(summary.get("avg_kp"), "%"), _BDU_ACCENT),
               ("场均击杀", _bdu_number(summary.get("avg_kills")), _BDU_TEXT)]
    for index, (label, value, color) in enumerate(metrics):
        x = 22 + index * 196
        panel(x, 367, x + 187, 437)
        text(x + 12, 374, label, 14, _BDU_MUTED)
        text(x + 12, 394, value, 27, color, 164)
    text(22, 447, "最新", 14, _BDU_MUTED)
    text(760, 447, "较早", 14, _BDU_MUTED)
    for index, row in enumerate(rows[:15]):
        x = 22 + index * 52
        result = row.get("win")
        color = _BDU_GREEN if result is True else _BDU_RED if result is False else (89, 104, 124)
        panel(x, 471, x + 46, 492, color)
        text(x + 14, 472, "胜" if result is True else "负" if result is False else "—", 14, _BDU_BG)

    modes = payload.get("view_modes") or {}
    text(22, 507, "近期模式分布", 18, _BDU_MUTED)
    colors = [(86, 139, 197), (148, 124, 195), (74, 162, 143),
              (200, 158, 85), (190, 112, 145), (122, 137, 155)]
    offset = 22
    for index, (key, value) in enumerate(modes.items()):
        n = int(value.get("count") or 0)
        size = round(776 * n / max(count, 1))
        if size > 0:
            draw.rectangle((offset, 536, min(797, offset + size - 1), 546), fill=colors[index % len(colors)])
        offset += size
        x, y = 22 + (index % 3) * 262, 555 + (index // 3) * 23
        text(x, y, f"● {BDU_MODE_NAMES.get(key, key)} {n}场", 16, colors[index % len(colors)], 251)

    panel(22, 608, 798, 687)
    text(36, 616, "最近一场", 16, _BDU_MUTED)
    if rows:
        row = rows[0]
        if not _bdu_local_icon(ctx, image, _champion_icon_url(row.get("champion_id")), 36, 637, 40):
            panel(36, 637, 76, 677, (43, 63, 85))
        text(88, 640, row.get("champion") or "未知英雄", 22, max_width=245)
        text(343, 616, f"{row.get('queue')} · {format_duration(row.get('duration'))}", 16, _BDU_MUTED, 410)
        color = _BDU_GREEN if row.get("win") is True else _BDU_RED if row.get("win") is False else _BDU_TEXT
        text(343, 642, f"{_bdu_result(row)} · {_bdu_kda(row)}", 27, color, 440)
    else:
        text(36, 647, "近期详细战绩暂不可用" if payload.get("history_available") is False else "暂无可用近期对局", 20, _BDU_MUTED)
    text(22, 701, payload.get("view_summary_text") or "", 18, _BDU_ACCENT, 775)
    if payload.get("is_stale"):
        text(22, 727, "历史记录采集：" + str(payload.get("snapshot_updated_at") or "未知"), 14, _BDU_MUTED, 775)
    _draw_bdu_annotations(draw, width, 750, annotations)
    draw.line((22, 751 + extra, 798, 751 + extra), fill=(42, 57, 78))
    text(22, 763 + extra, image_footer_left(), 14, _BDU_MUTED, 370)
    text(430, 763 + extra, image_footer_right(), 14, _BDU_MUTED, 368)
    return encode_png_limited(image, max_bytes=(100 if annotations else 80) * 1024)


def _bdu_list(ctx: AppContext, payload: Dict[str, Any], annotations: tuple[str, ...]) -> bytes:
    from PIL import Image, ImageDraw
    rows = (payload.get("view_rows") or [])[:15]
    width, outer, row_h = 960, 22, 88
    rows_end = 132 + max(1, len(rows)) * row_h
    height = rows_end + 60 + _bdu_annotation_height(annotations)
    image = Image.new("RGB", (width, height), _BDU_BG)
    draw = ImageDraw.Draw(image)
    title, main, small, tiny = (load_image_font(29, bold=True), load_image_font(20),
                                 load_image_font(15), load_image_font(12))
    def text(x, y, value, font=small, color=_BDU_TEXT, max_width=900):
        draw.text((x, y), fit_text(draw, value, font, max_width), font=font, fill=color)
    text(outer, 18, f"{payload.get('name')} · 战绩列表", title)
    text(outer, 57, f"{battle_source_label(payload)} · {len(rows)}场 · 最新在前", main, _BDU_MUTED)
    text(outer, 85, "记录时间：北京时间", small, _BDU_MUTED)
    if payload.get("is_stale"):
        text(outer, 105, "历史记录采集：" + str(payload.get("snapshot_updated_at") or "未知"), small, _BDU_MUTED)
    for i, row in enumerate(rows, 1):
        y = 132 + (i - 1) * row_h
        color = _BDU_GREEN if row.get("win") is True else _BDU_RED if row.get("win") is False else _BDU_MUTED
        draw.rounded_rectangle((outer, y, width - outer, y + 80), radius=9, fill=_BDU_PANEL)
        draw.rectangle((outer, y + 7, outer + 4, y + 73), fill=color)
        text(outer + 12, y + 8, f"#{i:02d}", small, color)
        _bdu_local_icon(ctx, image, _champion_icon_url(row.get("champion_id")), outer + 12, y + 29, 38)
        text(outer + 61, y + 10, row.get("champion"), main, max_width=180)
        text(outer + 61, y + 40, row.get("queue"), small, _BDU_MUTED, 180)
        text(264, y + 7, f"{_bdu_result(row)} · {_bdu_kda(row)}", main, color, 235)
        text(264, y + 37, f"伤害 {_bdu_number(row.get('damage'))}", small, _BDU_MUTED)
        for j, item in enumerate((row.get("items") or [])[:7]):
            x = 510 + j * 31
            draw.rounded_rectangle((x, y + 9, x + 27, y + 36), radius=4, fill=(43, 55, 74))
            if item and not _bdu_local_icon(ctx, image, _item_icon_url(item), x, y + 9, 27):
                text(x + 1, y + 14, str(item), tiny, _BDU_MUTED, 26)
        skills = "/".join(str(v) for v in row.get("spells", []) if v) or "-"
        runes = "/".join(str(v) for v in (row.get("runes") or [])[:2] if v) or "-"
        text(510, y + 43, "技能 " + skills, small, _BDU_MUTED, 220)
        text(510, y + 62, "符文 " + runes, tiny, _BDU_MUTED, 220)
        text(744, y + 12, row.get("game_time") or "时间未知", small, _BDU_MUTED, 190)
        text(744, y + 41, format_duration(row.get("duration")), small, _BDU_TEXT, 190)
    if not rows:
        text(outer, 144, "当前范围暂无有效对局", main)
    _draw_bdu_annotations(draw, width, rows_end + 7, annotations)
    text(outer, height - 39, image_footer_left(), small, _BDU_MUTED, 440)
    return encode_png_limited(image, max_bytes=450 * 1024)


@measured("render", image=True)
def build_bdu_image_response(ctx: AppContext, payload: Dict[str, Any], text: str,
                             annotations: tuple[str, ...] = ()) -> Response:
    try:
        view = payload.get("view")
        if view == "overview":
            encoded = _bdu_overview(ctx, payload, annotations)
            budget = 100 * 1024
        elif view == "list":
            encoded = _bdu_list(ctx, payload, annotations)
            budget = 450 * 1024
        else:
            # The shared text card has a bounded line count and no external
            # asset dependency. It preserves the same business projection.
            response = build_query_text_card_response("battle", text, {
                **payload, "source": battle_source_label(payload),
            })
            encoded = bytes(response.body)
            budget = 450 * 1024
        if not encoded or len(encoded) > budget:
            return Response(status_code=503)
        asset_cache = getattr(ctx, "image_asset_cache", None)
        if asset_cache is not None and view in ("overview", "list"):
            rows = (payload.get("view_rows") or [])[:1 if view == "overview" else 15]
            urls = [_profile_icon_url(payload.get("profile_icon"))]
            urls.extend(_champion_icon_url(row.get("champion_id")) for row in rows)
            if view == "list":
                urls.extend(_item_icon_url(item) for row in rows for item in row.get("items", []))
            # Existing bounded refresh queue only; never enable blocking mode
            # for a user-facing BDU product, even with an env override.
            try:
                prefetch_image_urls(asset_cache, urls, max_assets=72 if view == "list" else 2,
                                    blocking_network=False)
            except Exception:
                # Decorative cache failure cannot discard an already encoded
                # valid business image.
                logger.warning("bdu decorative refresh unavailable")
        return Response(content=encoded, media_type="image/png", headers={
            "X-Image-Bytes": str(len(encoded)), "X-Image-Cache": "miss",
            "X-Image-Assets": "local-only", "Cache-Control": "no-store",
        })
    except Exception as exc:
        logger.warning("bdu image failed: %s", type(exc).__name__)
        return Response(status_code=503)
