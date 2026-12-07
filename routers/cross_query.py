import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from renderers.cross_image import build_cross_image_response
from renderers.cross_svg import build_cross_svg_response
from services.service_quality import mark_result, mark_delivery
from services.cross_query_service import query_cross
from services.cross_formatter import BattleAccessError, BattleIdentityError

router = APIRouter()
logger = logging.getLogger("LOLDataSystem")


@router.get("/cross_query")
async def cross_query(
    request: Request,
    name: str = Query(..., description="召唤师名称"),
    region: Optional[str] = Query(None, description="大区名称"),
    output: str = Query("pretty", description="输出格式：pretty、raw、image 或 svg"),
):
    name = name.strip()
    region_str = region.strip() if region else None
    output_format = output.strip().lower()
    if not name:
        return JSONResponse(status_code=400, content={"error": "缺少参数 name"})

    ctx = getattr(request.app.state, "ctx", None)
    if ctx is None:
        return JSONResponse(status_code=503, content={"error": "应用上下文不可用"})

    logger.info("battle query received")
    try:
        payload = await query_cross(ctx, name=name, region=region_str, output_format=output_format)
        mark_result("battle", payload)
        if output_format == "image":
            mark_delivery("image")
            return await asyncio.to_thread(build_cross_image_response, ctx, payload)
        if output_format == "svg":
            mark_delivery("svg")
            return build_cross_svg_response(payload)
        return payload
    except (BattleAccessError, BattleIdentityError) as exc:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})
    except Exception as exc:
        logger.warning("battle query failed: %s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"error": "战绩查询暂不可用"})
