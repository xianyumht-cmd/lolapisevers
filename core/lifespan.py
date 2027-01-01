import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from core.context import create_app_context
from services.service_quality import QualityWriter, configure_so1
from services.storage_governance import StorageWorker
from services.target_file_watch_runtime import create_target_file_watch_service
from services.wegame_gateway_client import wrap_so1_with_wegame_fallback


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger = logging.getLogger("LOLDataSystem")
    ctx = None
    client = None
    target_file_watch_service = None
    writer = None
    storage_worker = None
    try:
        writer = QualityWriter(build=app.state.build_info.get("commit_sha"))
        writer.start()
        app.state.quality_writer = writer
    except Exception as exc:
        logger.warning("quality startup failed: %s", type(exc).__name__)

    try:
        ctx = create_app_context(config=app.state.config)
        try:
            ctx.so1_client = wrap_so1_with_wegame_fallback(
                ctx.so1_client,
                gateway_url=ctx.config.wegame_gateway_url,
                gateway_token=ctx.config.wegame_gateway_token,
                gateway_timeout=ctx.config.wegame_gateway_timeout,
                fallback_timeout=ctx.config.wegame_fallback_timeout,
            )
        except Exception as exc:
            logger.warning("wegame fallback init failed: %s", type(exc).__name__)
        app.state.ctx = ctx
        app.state.so1_client = ctx.so1_client
        client = ctx.so1_client
        transport = ctx.config.so1_transport
        configure_so1(transport, len(getattr(client, "_accounts", ())) if transport == "pure" else 1,
                      getattr(client, "_max_concurrent_pages", None))
    except Exception as exc:
        logger.error("startup application context creation failed: %s", type(exc).__name__)

    if ctx is not None:
        try:
            await asyncio.to_thread(ctx.start)
        except Exception as exc:
            logger.error("startup application context failed: %s", type(exc).__name__)

    if ctx is not None:
        try:
            storage_worker = StorageWorker(ctx, build=app.state.build_info.get("commit_sha"))
            storage_worker.start()
        except Exception as exc:
            logger.warning("storage worker startup failed: %s", type(exc).__name__)

    try:
        if client is not None:
            await client.init_browser()
    except Exception as exc:
        logger.error("startup browser init failed: %s", exc)

    try:
        target_file_watch_service = create_target_file_watch_service()
        app.state.target_file_watch_service = target_file_watch_service
        await target_file_watch_service.start()
    except Exception as exc:
        logger.error("startup target file watch failed: %s", type(exc).__name__)

    try:
        yield
    finally:
        try:
            if target_file_watch_service is not None:
                await target_file_watch_service.stop()
        except Exception as exc:
            logger.error("shutdown target file watch failed: %s", type(exc).__name__)
        try:
            if client is not None:
                await client.close_browser()
        except Exception as exc:
            logger.error("shutdown browser close failed: %s", exc)
        finally:
            if storage_worker is not None:
                await asyncio.to_thread(storage_worker.stop)
            app.state.quality_writer = None
            if writer is not None:
                await asyncio.to_thread(writer.stop)
