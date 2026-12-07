import asyncio
import logging
from services.service_quality import measured
from datetime import datetime
from typing import Any, Dict, Optional

from db import Database
from services.storage_governance import snapshot_is_current

LOG = logging.getLogger(__name__)


@measured("snapshot")
async def upsert_cross_snapshot(
    db: Optional[Database],
    *,
    query_name: str,
    region: str,
    display_name: str,
    payload_pretty: Dict[str, Any],
    payload_raw: Optional[Dict[str, Any]],
) -> None:
    if db is None:
        return
    try:
        observed_ms = payload_pretty.get("data_updated_at_ms")
        observed_at = datetime.fromtimestamp(observed_ms / 1000) if type(observed_ms) is int else datetime.now()
        await asyncio.to_thread(
            db.upsert_cross_snapshot,
            query_name=query_name,
            region=region,
            display_name=display_name,
            payload_pretty=payload_pretty,
            payload_raw=payload_raw,
            is_success=True,
            updated_at=observed_at,
        )
    except Exception as exc:
        # Persistence is an optional fallback, never the live-query result.
        LOG.warning("cross snapshot write unavailable: %s", type(exc).__name__)


@measured("snapshot")
async def get_cross_snapshot(db: Optional[Database], *, query_name: str, region: str) -> Optional[Dict[str, Any]]:
    if db is None:
        return None
    try:
        row = await asyncio.to_thread(db.get_cross_snapshot, query_name=query_name, region=region)
        return row if row and snapshot_is_current(row.get("updated_at")) else None
    except Exception as exc:
        LOG.warning("cross snapshot read unavailable: %s", type(exc).__name__)
        return None
