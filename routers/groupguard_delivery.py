from __future__ import annotations

import asyncio
import json
import logging
import time
from functools import partial
from typing import Any, Dict, Mapping

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from renderers.cross_image import build_cross_image_response, build_bdu_image_response
from renderers.query_text_card import build_query_text_card_response
from renderers.shard_image import build_shard_image_response
from routers.aram_augments import _build_cached_image_response
from services.service_quality import bind_request, mark_result, mark_delivery, mark_query_failure, delivery_timing, measured
from services.api_parser_center import LolBanQueryError
from services.aram_augments_service import query_aram_augments
from services.battle_delivery import (
    BATTLE_MODES, BATTLE_QUERY_VERSION, BATTLE_VIEWS, MODE_FILTER_VIEWS, BattleQueryIntent,
    battle_image_annotations, battle_meta, battle_structured_result, canonical_battle_intent,
    format_battle_text, format_battle_time_text, format_battle_view_text,
    resolve_battle_context, select_battle_view,
)
from services.contact_risk_report_delivery import (
    contact_risk_report_meta,
    format_contact_risk_report_text,
    report_contact_risk,
)
from services.contact_risk_service import (
    contact_risk_meta,
    format_contact_risk_text,
    query_contact_risk,
)
from services.cross_query_service import query_cross, query_cross_time
from services.cross_formatter import BattleAccessError, BattleIdentityError
from services.dynamic_query_service import dynamic_meta, format_dynamic_text, query_dynamic
from services.groupguard_protocol import (
    DELIVERY_PROTOCOL, canonical_feature, canonical_report_feature,
    legacy_battle_help_text, parse_legacy_battle_tail,
)
from services.lol_static import REGION_CODE_NAMES
from services.lolban_runtime import get_lolban_service
from services.lolban_service import format_lolban_text, valid_qq
from services.main_control_security import require_control_access
from services.query_delivery import (
    choose_text_delivery,
    error_envelope,
    format_aram_text,
    format_shard_text,
    image_delivery,
    normalize_capabilities,
    normalize_preferred,
    request_id,
    safe_client_request_id,
    safe_meta,
    success_envelope,
)
from services.shard_service import query_shard


router = APIRouter()
logger = logging.getLogger("LOLDataSystem")

_IMAGE_FEATURES = {
    "shard",
    "aram",
    "battle",
    "lolban",
    "scammer",
    "peer",
    "dynamic",
}


def _canonical_feature(value: Any) -> str:
    return canonical_feature(value)


def _canonical_report_feature(value: Any) -> str:
    return canonical_report_feature(value)


def _error_code(status_code: int) -> tuple[str, bool, int]:
    if status_code == 400:
        return "invalid_query", False, 0
    if status_code == 404:
        return "not_found", False, 0
    if status_code == 409:
        return "conflict", False, 0
    if status_code in {408, 429}:
        return "temporarily_unavailable", True, 15
    if status_code >= 500:
        return "temporarily_unavailable", True, 30
    return "request_failed", False, 0


def _json_error(
    *,
    feature: str,
    status_code: int,
    message: str,
    client_request_id: str,
    server_request_id: str,
    business_code: str = "",
    protocol: str = DELIVERY_PROTOCOL,
) -> JSONResponse:
    code, retryable, retry_after = _error_code(status_code)
    return JSONResponse(
        status_code=status_code,
        content=error_envelope(
            feature=feature or "unknown",
            code=business_code or code,
            user_message=message,
            retryable=retryable,
            retry_after_seconds=retry_after,
            client_request_id=client_request_id,
            server_request_id=server_request_id,
            protocol=protocol,
        ),
    )


def _image_response_ok(response: Response) -> bool:
    return (
        int(getattr(response, "status_code", 500) or 500) < 400
        and str(getattr(response, "media_type", "") or "").lower().startswith("image/")
        and bool(getattr(response, "body", b""))
    )


def _filename(feature: str, payload: Mapping[str, Any]) -> str:
    hero = payload.get("hero") if isinstance(payload.get("hero"), Mapping) else {}
    identity = str(
        hero.get("alias")
        or hero.get("name")
        or payload.get("name")
        or payload.get("qq")
        or payload.get("identifier_value")
        or "result"
    ).strip()
    safe = "".join(
        ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in identity
    ).strip("-")
    return f"{feature}-{safe or 'result'}.png"


@measured("image_prepare")
async def _render_feature_image(
    request: Request,
    feature: str,
    payload: Dict[str, Any],
    text: str,
    annotations: tuple[str, ...] = (),
) -> Response:
    ctx = getattr(request.app.state, "ctx", None)
    if feature == "shard":
        return await asyncio.to_thread(build_shard_image_response, ctx, payload)
    if feature == "battle":
        if payload.get("view"):
            return await asyncio.to_thread(build_bdu_image_response, ctx, payload, text, annotations)
        return await asyncio.to_thread(build_cross_image_response, ctx, payload)
    if feature == "aram":
        return await asyncio.to_thread(
            _build_cached_image_response,
            ctx,
            payload,
            request.headers.get("if-none-match", ""),
        )
    return await asyncio.to_thread(
        build_query_text_card_response,
        feature,
        text,
        payload,
    )


def _delivery_for_text(
    text: str,
    capabilities: Mapping[str, bool],
    preferred: str,
):
    delivery = choose_text_delivery(text, capabilities, preferred)
    if delivery is None:
        raise ValueError("客户端未声明可用的文本或转发能力")
    return delivery


def _meta_for_feature(
    feature: str,
    payload: Mapping[str, Any],
    *,
    delivery_fallback: str = "",
    canonical: bool = False,
):
    if feature == "battle":
        return battle_meta(payload, delivery_fallback=delivery_fallback, canonical=canonical)
    if feature in {"scammer", "peer"}:
        meta = dict(contact_risk_meta(payload))
        meta["delivery_fallback"] = str(delivery_fallback or "")
        return meta
    if feature == "dynamic":
        meta = dict(dynamic_meta(payload))
        meta["delivery_fallback"] = str(delivery_fallback or "")
        return meta
    return safe_meta(payload, delivery_fallback=delivery_fallback)


def _identifier_parameters(parameters: Mapping[str, Any]) -> tuple[str, str]:
    identifier_type = str(
        parameters.get("identifier_type") or parameters.get("type") or ""
    ).strip()
    if not identifier_type:
        identifier_type = (
            "wechat" if parameters.get("wechat") or parameters.get("wx") else "qq"
        )
    identifier = str(
        parameters.get("identifier")
        or parameters.get("account")
        or parameters.get("qq")
        or parameters.get("wechat")
        or parameters.get("wx")
        or ""
    ).strip()
    return identifier_type, identifier


QUERY_PROTOCOL = "lol-query.v1"
_MAX_QUERY_REQUEST_BYTES = 512 * 1024
_QUERY_FIELDS = {
    "battle": {"name", "region", "view", "mode", "match_index", "battle_context"},
    "shard": {"hero"},
    "aram": {"hero"},
    "lolban": {"qq"},
    "scammer": {"identifier_type", "identifier"},
    "peer": {"identifier_type", "identifier"},
    "dynamic": {"command_id"},
}
_QUERY_REQUIRED = {
    "battle": {"name"}, "shard": {"hero"}, "aram": {"hero"}, "lolban": {"qq"},
    "scammer": {"identifier_type", "identifier"}, "peer": {"identifier_type", "identifier"},
    "dynamic": {"command_id"},
}
_OUTPUTS = ("auto", "image", "text", "forward")
_LEGACY_BATTLE_HINTS = {
    "overview": ("更多：列表 / 第N场 / 排位 / 英雄 / 表现 / 模式 / 时间 / 帮助",
                 ("更多：列表 / 第N场 / 排位 / 英雄 / 表现 / 模式 / 时间",)),
    "list": ("可用 第N场 查询当前列表的指定记录（5分钟内）",
             ("可用 第N场 查询当前列表的指定记录（5分钟内）",)),
}


@router.get("/api/v1/query/capabilities")
async def query_capabilities():
    features = {key: {"outputs": _OUTPUTS, "required_parameters": sorted(_QUERY_REQUIRED[key]),
                      "parameters": sorted(fields)} for key, fields in _QUERY_FIELDS.items()}
    features["battle"].update(
        outputs=(*_OUTPUTS, "structured"), views=BATTLE_VIEWS, modes=BATTLE_MODES,
        regions=sorted(REGION_CODE_NAMES), mode_filter_views=MODE_FILTER_VIEWS,
        time_outputs=("text", "structured"), annotation_views=("overview", "list"),
        annotation_max_lines=6, annotation_max_line_chars=40,
    )
    features["dynamic"]["configured_parameters"] = True
    return JSONResponse({"protocols": [QUERY_PROTOCOL, DELIVERY_PROTOCOL], "features": features},
                        headers={"Cache-Control": "max-age=300"})


def _validate_canonical_query(body: Dict[str, Any], feature: str) -> None:
    if body.keys() - {"protocol", "feature", "parameters", "preferred", "capabilities", "request_id", "annotations"}:
        raise ValueError("unsupported query field")
    if "request_id" in body and not isinstance(body["request_id"], str):
        raise ValueError("request_id must be a string")
    parameters = body.get("parameters")
    if not isinstance(parameters, dict) or not _QUERY_REQUIRED[feature] <= parameters.keys():
        raise ValueError("missing required parameters")
    if feature != "dynamic" and parameters.keys() - _QUERY_FIELDS[feature]:
        raise ValueError("unsupported business parameter")
    if feature != "battle":
        limit = 1000 if feature == "dynamic" else 128
        if len(parameters) > 33 or any(
            not isinstance(value, str) or not value.strip() or len(value) > limit
            for value in parameters.values()
        ):
            raise ValueError("invalid business parameters")
    allowed = (*_OUTPUTS, "structured") if feature == "battle" else _OUTPUTS
    if body.get("preferred", "auto") not in allowed:
        raise ValueError("unsupported output format")
    capabilities = body.get("capabilities", {})
    if (not isinstance(capabilities, dict) or capabilities.keys() - {"text", "image", "forward"}
            or any(type(value) is not bool for value in capabilities.values())):
        raise ValueError("capabilities must contain boolean values for text, image or forward")
    if feature in {"scammer", "peer"} and parameters["identifier_type"] not in ("qq", "wechat"):
        raise ValueError("unsupported identifier type")


@router.post("/api/v1/query")
async def canonical_query(request: Request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > _MAX_QUERY_REQUEST_BYTES:
            return _json_error(
                feature="unknown", status_code=413, message="Query request exceeds the size limit",
                client_request_id="", server_request_id=request_id(),
                business_code="request_too_large", protocol=QUERY_PROTOCOL,
            )
        data.extend(chunk)
    try:
        body = json.loads(data.decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError("JSON object required")
    except (ValueError, RecursionError):
        return _json_error(
            feature="unknown", status_code=400, message="Expected a UTF-8 JSON object",
            client_request_id="", server_request_id=request_id(),
            business_code="invalid_request", protocol=QUERY_PROTOCOL,
        )
    return await _query(request, body, canonical=True)


@router.post("/api/v1/groupguard/query")
async def groupguard_query(request: Request, body: Dict[str, Any]):
    return await _query(request, body, canonical=False)


async def _query(request: Request, body: Any, *, canonical: bool):
    server_request_id = request_id()
    bind_request("unknown", server_request_id)
    protocol = QUERY_PROTOCOL if canonical else DELIVERY_PROTOCOL
    query_error = partial(_json_error, protocol=protocol)
    query_success = partial(success_envelope, protocol=protocol)
    if not isinstance(body, dict):
        body = {}
    try:
        client_request_id = safe_client_request_id(body.get("request_id"))
    except ValueError as exc:
        return query_error(
            feature="unknown",
            status_code=400,
            message=str(exc),
            client_request_id="",
            server_request_id=server_request_id,
        )
    raw_feature = body.get("feature")
    feature = raw_feature if canonical and isinstance(raw_feature, str) and raw_feature in _QUERY_FIELDS else ""
    if not canonical:
        feature = _canonical_feature(raw_feature)
    bind_request(feature, server_request_id, client_request_id)
    parameters = body.get("parameters") if isinstance(body.get("parameters"), dict) else {}
    capabilities = normalize_capabilities(body.get("capabilities"))
    preferred = normalize_preferred(body.get("preferred"))

    if canonical and body.get("protocol") != QUERY_PROTOCOL:
        return query_error(
            feature=feature, status_code=400, message="Unsupported query protocol",
            client_request_id=client_request_id, server_request_id=server_request_id,
            business_code="unsupported_contract",
        )
    if not feature:
        return query_error(
            feature="unknown",
            status_code=400,
            message="不支持的查询功能",
            business_code="unsupported_feature" if canonical else "",
            client_request_id=client_request_id,
            server_request_id=server_request_id,
        )

    annotations: tuple[str, ...] = ()
    battle_request = None
    structured = False
    if canonical:
        try:
            _validate_canonical_query(body, feature)
            structured = body.get("preferred") == "structured"
            if feature == "battle":
                battle_request = canonical_battle_intent(parameters)
            if "annotations" in body:
                if (battle_request is None or battle_request[1].view not in {"overview", "list"}
                        or structured or preferred not in {"auto", "image"} or not capabilities["image"]):
                    raise ValueError("annotations require image delivery for overview or list")
                annotations = battle_image_annotations(body["annotations"])
        except ValueError as exc:
            return query_error(
                feature=feature, status_code=400, message=str(exc),
                client_request_id=client_request_id, server_request_id=server_request_id,
            )

    ctx = getattr(request.app.state, "ctx", None)
    if feature in {
        "shard",
        "aram",
        "battle",
        "scammer",
        "peer",
        "dynamic",
    } and ctx is None:
        return query_error(
            feature=feature,
            status_code=503,
            message="查询服务暂不可用，请稍后再试",
            client_request_id=client_request_id,
            server_request_id=server_request_id,
        )

    try:
        if feature == "lolban":
            qq = str(parameters.get("qq") or "").strip()
            if not valid_qq(qq):
                return query_error(
                    feature=feature,
                    status_code=400,
                    message="请输入有效的QQ号（5-11位数字）",
                    client_request_id=client_request_id,
                    server_request_id=server_request_id,
                )
            payload, _source, _ttl = await get_lolban_service().get_result(qq)
            text = format_lolban_text(payload)
        elif feature == "dynamic":
            command_id = str(parameters.get("command_id") or "").strip()
            payload = await query_dynamic(ctx, command_id, parameters)
            text = format_dynamic_text(payload)
        elif feature in {"scammer", "peer"}:
            identifier_type, identifier = _identifier_parameters(parameters)
            payload = await query_contact_risk(
                ctx,
                feature,
                identifier_type,
                identifier,
            )
            text = format_contact_risk_text(payload)
        elif feature == "battle":
            has_tail = not canonical and "query_tail" in parameters
            if battle_request is not None:
                name, intent = battle_request
                region = intent.region or None
            else:
                name = str(parameters.get("name") or parameters.get("player_id") or "").strip()
                region = str(parameters.get("region") or "").strip() or None
                intent = None
                if has_tail:
                    try:
                        intent = parse_legacy_battle_tail(parameters["query_tail"], region=region or "")
                    except ValueError as exc:
                        return query_error(
                            feature=feature, status_code=400, message=str(exc),
                            client_request_id=client_request_id, server_request_id=server_request_id,
                        )
                    region = intent.region or None
            if intent is not None and intent.view == "help":
                payload = {"source": "local", "battle_query_version": BATTLE_QUERY_VERSION}
                payload["view"] = "help"
                text = legacy_battle_help_text()
                preferred = "text"
            else:
                if not name:
                    return query_error(
                        feature=feature,
                        status_code=400,
                        message="请输入玩家ID，例如：张三#12345",
                        client_request_id=client_request_id,
                        server_request_id=server_request_id,
                    )
                if intent is not None and intent.view == "time":
                    payload = await query_cross_time(ctx, name=name, region=region)
                    payload = {**payload, "battle_query_version": BATTLE_QUERY_VERSION}
                    payload["view"] = "time"
                    text = format_battle_time_text(payload) if not structured else ""
                    preferred = "text"
                else:
                    intent = intent or BattleQueryIntent(region=region or "")
                    match_key = None
                    if intent.view == "match":
                        try:
                            match_key = resolve_battle_context(parameters.get("battle_context"),
                                                               name, region or "", intent.mode, intent.match_index)
                        except ValueError as exc:
                            return query_error(
                                feature=feature, status_code=400, message=str(exc),
                                business_code="invalid_battle_context" if canonical else "",
                                client_request_id=client_request_id, server_request_id=server_request_id,
                            )
                    can_render_match = not structured and preferred in {"auto", "image"} and capabilities["image"]
                    payload = await query_cross(
                        ctx, name=name, region=region, output_format="pretty",
                        image_match_key=match_key if can_render_match else None,
                    )
                    # The legacy direct endpoint keeps its old ten-row projection.
                    # Group delivery consumes the versioned model.
                    if isinstance(payload.get("battle_v2"), dict):
                        payload = select_battle_view(payload, intent, name=name, region=region or "",
                                                     match_key=match_key)
                        text = format_battle_view_text(payload) if not structured else ""
                        if not canonical and intent.view in _LEGACY_BATTLE_HINTS:
                            hint_text, annotations = _LEGACY_BATTLE_HINTS[intent.view]
                            text += "\n" + hint_text
                    elif intent.view == "overview" and not intent.mode and not has_tail and not canonical:
                        text = format_battle_text(payload)
                    else:
                        raise ValueError("战绩数据版本不兼容，请稍后重新查询")
        else:
            hero = str(parameters.get("hero") or "").strip()
            if not hero:
                return query_error(
                    feature=feature,
                    status_code=400,
                    message="请输入英雄中文名、称号或英文名",
                    client_request_id=client_request_id,
                    server_request_id=server_request_id,
                )
            if feature == "shard":
                payload = await query_shard(ctx, hero=hero)
                text = format_shard_text(payload)
            else:
                payload = await query_aram_augments(ctx, hero=hero)
                text = format_aram_text(payload)

        mark_result(feature, payload)
        if structured:
            result = query_success(
                feature=feature, delivery={}, meta=battle_meta(payload, canonical=True),
                client_request_id=client_request_id, server_request_id=server_request_id,
            )
            del result["delivery"]
            result["result"] = battle_structured_result(payload)
            mark_delivery("structured")
            return JSONResponse(content=result)
        data_ready = time.perf_counter()
        render_started = render_finished = None
        wants_image = (
            feature in _IMAGE_FEATURES
            and preferred in {"auto", "image"}
            and capabilities.get("image", False)
        )
        fallback_reason = ""
        if preferred == "image" and feature not in _IMAGE_FEATURES:
            fallback_reason = "image_not_supported"

        if wants_image:
            render_started = time.perf_counter()
            rendered = await _render_feature_image(
                request,
                feature,
                payload,
                text,
                annotations,
            )
            render_finished = time.perf_counter()
            if _image_response_ok(rendered):
                delivery_started = time.perf_counter()
                delivery = image_delivery(
                    bytes(rendered.body),
                    mime_type=str(rendered.media_type or "image/png"),
                    filename=_filename(feature, payload),
                )
                mark_delivery("image")
                meta = _meta_for_feature(feature, payload, canonical=canonical)
                timing = delivery_timing(data_ready, delivery_started, render_started, render_finished, rendered)
                if timing is not None:
                    meta["timing"] = timing
                return JSONResponse(
                    content=query_success(
                        feature=feature,
                        delivery=delivery,
                        meta=meta,
                        client_request_id=client_request_id,
                        server_request_id=server_request_id,
                    )
                )
            fallback_reason = "image_render_failed"

        delivery_started = time.perf_counter()
        delivery = _delivery_for_text(
            text,
            capabilities,
            preferred if preferred != "image" else "auto",
        )
        mark_delivery("forward" if delivery.get("kind") == "forward" else "text", bool(fallback_reason))
        meta = _meta_for_feature(feature, payload, delivery_fallback=fallback_reason, canonical=canonical)
        timing = delivery_timing(data_ready, delivery_started, render_started, render_finished)
        if timing is not None:
            meta["timing"] = timing
        return JSONResponse(
            content=query_success(
                feature=feature,
                delivery=delivery,
                meta=meta,
                client_request_id=client_request_id,
                server_request_id=server_request_id,
            )
        )
    except (BattleAccessError, BattleIdentityError) as exc:
        return query_error(
            feature=feature, status_code=exc.status_code, message=exc.detail,
            client_request_id=client_request_id, server_request_id=server_request_id,
            business_code="permission_denied" if isinstance(exc, BattleAccessError) else "identity_mismatch",
        )
    except LolBanQueryError as exc:
        mark_query_failure(exc)
        logger.warning("groupguard query failed feature=%s error=%s", feature, exc.code)
        return query_error(
            feature=feature,
            status_code=exc.status_code,
            message=str(exc),
            client_request_id=client_request_id,
            server_request_id=server_request_id,
            business_code=exc.code,
        )
    except ValueError as exc:
        return query_error(
            feature=feature,
            status_code=406,
            message="无法生成请求的查询结果" if canonical else str(exc),
            client_request_id=client_request_id,
            server_request_id=server_request_id,
        )
    except Exception as exc:
        status_code = int(getattr(exc, "status_code", 503) or 503)
        detail = str(getattr(exc, "detail", "") or "")
        if status_code >= 500:
            logger.warning(
                "groupguard delivery failed feature=%s request_id=%s error=%s",
                feature, server_request_id, type(exc).__name__,
            )
            detail = "查询服务暂不可用，请稍后再试"
        elif not detail:
            detail = "查询失败，请检查参数"
        return query_error(
            feature=feature,
            status_code=status_code,
            message=detail,
            client_request_id=client_request_id,
            server_request_id=server_request_id,
        )


@router.post("/api/v1/groupguard/report")
async def groupguard_report(request: Request, body: Dict[str, Any]):
    server_request_id = request_id()
    body = body if isinstance(body, dict) else {}
    try:
        require_control_access(request)
    except Exception as exc:
        return _json_error(
            feature="unknown",
            status_code=int(getattr(exc, "status_code", 403) or 403),
            message=str(getattr(exc, "detail", "") or "举报接口需要管理员凭据"),
            client_request_id="",
            server_request_id=server_request_id,
        )
    try:
        client_request_id = safe_client_request_id(body.get("request_id"))
    except ValueError as exc:
        return _json_error(
            feature="unknown",
            status_code=400,
            message=str(exc),
            client_request_id="",
            server_request_id=server_request_id,
        )
    feature = _canonical_report_feature(body.get("feature"))
    parameters = body.get("parameters") if isinstance(body.get("parameters"), dict) else {}
    capabilities = normalize_capabilities(body.get("capabilities"))
    preferred = normalize_preferred(body.get("preferred"))

    if not feature:
        return _json_error(
            feature="unknown",
            status_code=400,
            message="不支持的举报功能",
            client_request_id=client_request_id,
            server_request_id=server_request_id,
        )
    if not client_request_id:
        return _json_error(
            feature=feature,
            status_code=400,
            message="举报请求必须提供 request_id",
            client_request_id="",
            server_request_id=server_request_id,
        )

    ctx = getattr(request.app.state, "ctx", None)
    if ctx is None:
        return _json_error(
            feature=feature,
            status_code=503,
            message="举报服务暂不可用，请稍后再试",
            client_request_id=client_request_id,
            server_request_id=server_request_id,
        )

    try:
        identifier_type, identifier = _identifier_parameters(parameters)
        category = "peer" if feature == "peer_report" else "scammer"
        payload = await report_contact_risk(
            ctx,
            request_id=client_request_id,
            category=category,
            identifier_type=identifier_type,
            identifier_value=identifier,
            content=str(parameters.get("content") or parameters.get("evidence") or ""),
            source=str(
                body.get("client")
                or parameters.get("source")
                or "channel-client"
            ),
            actor_id=str(parameters.get("actor_id") or ""),
            group_id=str(parameters.get("group_id") or ""),
        )
        text = format_contact_risk_report_text(payload)
        delivery = _delivery_for_text(
            text,
            capabilities,
            preferred if preferred != "image" else "auto",
        )
        return JSONResponse(
            content=success_envelope(
                feature=feature,
                delivery=delivery,
                meta=contact_risk_report_meta(payload),
                client_request_id=client_request_id,
                server_request_id=server_request_id,
            )
        )
    except ValueError as exc:
        return _json_error(
            feature=feature,
            status_code=406,
            message=str(exc),
            client_request_id=client_request_id,
            server_request_id=server_request_id,
        )
    except Exception as exc:
        status_code = int(getattr(exc, "status_code", 503) or 503)
        detail = str(getattr(exc, "detail", "") or "")
        if status_code >= 500:
            logger.exception(
                "groupguard report failed feature=%s request_id=%s",
                feature,
                server_request_id,
            )
            detail = "举报服务暂不可用，请稍后再试"
        elif not detail:
            detail = "举报失败，请检查参数"
        return _json_error(
            feature=feature,
            status_code=status_code,
            message=detail,
            client_request_id=client_request_id,
            server_request_id=server_request_id,
        )
