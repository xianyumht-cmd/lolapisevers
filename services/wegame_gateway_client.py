"""WeGame LOL gateway fallback for battle-history queries.

The primary provider remains So1.  When a So1 battle query fails, the hybrid
client calls the WeGame gateway running on the Windows machine with a logged-in
WeGame client and returns the same legacy So1 raw shape that
``consume_cross_raw()`` and ``validate_battle_identity()`` already consume.

Configuration is resolved by ``core.config.load_config()`` and passed in by the
application lifespan; this module never reads global configuration itself and
never logs the gateway token or player identifiers.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, Optional

import requests

from so1_client import So1ClientError

logger = logging.getLogger("LOLDataSystem.wegame")

LEGACY_BASIC_URL = (
    "https://ww1.lolso1.com/game-lol/customize-summoner-basic-by-name-region"
)
LEGACY_RANKED_URL = (
    "https://ww1.lolso1.com/game-lol/origin-summoner-ranked-stats"
)
LEGACY_HISTORY_URL = (
    "https://ww1.lolso1.com/game-lol/customize-normal-match-history-simplified"
)

# Basic payload marker filtered from public raw output because it starts with
# ``_resolved_``.  It lets the battle service keep WeGame fallback results out
# of the So1 snapshot namespace without changing the wire model.
WEGAME_PROVIDER_FIELD = "_resolved_provider"
WEGAME_PROVIDER_VALUE = "wegame"


class WeGameGatewayError(RuntimeError):
    """Sanitized gateway failure: HTTP status + stable error kind only."""

    def __init__(self, status: int, kind: str, message: str = "") -> None:
        super().__init__(message or kind)
        self.status = int(status)
        self.kind = str(kind or "gateway_error")
        self.message = str(message or "")


def _safe_error_text(exc: Exception) -> str:
    if isinstance(exc, WeGameGatewayError):
        return f"status={exc.status} kind={exc.kind}"
    return type(exc).__name__


class WeGameGatewayClient:
    """Small synchronous client for the LAN WeGame gateway."""

    def __init__(self, base_url: str, token: str = "", timeout: float = 60.0) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        if not self.base_url:
            raise ValueError("wegame gateway base_url is required")
        self.token = str(token or "").strip()
        try:
            self.timeout = float(timeout)
        except (TypeError, ValueError):
            raise ValueError("wegame gateway timeout must be a positive number") from None
        if self.timeout <= 0:
            raise ValueError("wegame gateway timeout must be a positive number")

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["X-API-Key"] = self.token
        return headers

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            # A fresh Session per call keeps concurrent asyncio.to_thread
            # fallbacks thread-safe and avoids routing LAN calls via env proxies.
            with requests.Session() as session:
                session.trust_env = False
                response = session.get(
                    self.base_url + path,
                    params={k: v for k, v in (params or {}).items() if v is not None},
                    headers=self._headers(),
                    timeout=self.timeout,
                )
        except requests.RequestException as exc:
            raise WeGameGatewayError(0, "transport", type(exc).__name__) from None

        try:
            payload = response.json()
        except ValueError:
            payload = None

        if response.status_code != 200:
            if isinstance(payload, dict):
                kind = str(payload.get("error") or payload.get("detail") or "http_error")
                message = str(payload.get("message") or "")
            else:
                kind = "http_error"
                message = ""
            raise WeGameGatewayError(response.status_code, kind, message)

        if not isinstance(payload, dict):
            raise WeGameGatewayError(response.status_code, "bad_response")
        return payload

    def health(self) -> Dict[str, Any]:
        return self._get("/health")

    def cross_raw(
        self,
        name: str,
        region: Optional[str] = None,
        *,
        details: bool = True,
    ) -> Dict[str, Any]:
        return self._get(
            "/wegame/cross_raw",
            {
                "name": name,
                "region": region or None,
                "details": "1" if details else "0",
            },
        )

    def basic(self, name: str, region: Optional[str] = None) -> Dict[str, Any]:
        return self._get("/wegame/basic", {"name": name, "region": region or None})

    def query(
        self,
        name: str,
        region: Optional[str] = None,
        *,
        count: int = 10,
        details: int = 0,
    ) -> Dict[str, Any]:
        return self._get(
            "/wegame/query",
            {
                "name": name,
                "region": region or None,
                "count": count,
                "details": details,
            },
        )


def _mark_wegame_basic(basic: Dict[str, Any]) -> Dict[str, Any]:
    marked = dict(basic)
    marked[WEGAME_PROVIDER_FIELD] = WEGAME_PROVIDER_VALUE
    return marked


def _legacy_basic_from_raw(raw: Any) -> Optional[Dict[str, Any]]:
    """Extract a successful basic payload from a legacy So1 raw response."""
    if not isinstance(raw, dict):
        return None
    for url, payload in raw.items():
        if "/customize-summoner-basic-by-name-region" not in str(url):
            continue
        if (
            isinstance(payload, dict)
            and payload.get("success") is True
            and isinstance(payload.get("data"), dict)
        ):
            return payload["data"]
    return None


def _legacy_raw_usable(raw: Any) -> bool:
    """Whether So1 returned a usable battle payload or its recoverable partial.

    The recoverable partial-history signal stays on the primary path because
    ``query_cross`` intentionally recovers that case from a verified snapshot.
    """
    if _legacy_basic_from_raw(raw) is None:
        return False
    for url, payload in raw.items():
        if "/customize-normal-match-history-simplified" not in str(url):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("success") is True and isinstance(payload.get("data"), list):
            return True
        if payload.get("recoverable_history_failure") is True:
            return True
    return False


class WeGameSo1Adapter:
    """Presents the gateway's raw payload in the shape So1Client returns."""

    def __init__(self, gateway: WeGameGatewayClient) -> None:
        self.gateway = gateway

    async def query_summoner(
        self,
        summoner_name: str,
        region_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            raw = await asyncio.to_thread(
                self.gateway.cross_raw, summoner_name, region_name, details=True
            )
        except Exception as exc:
            logger.warning("wegame fallback query failed: %s", _safe_error_text(exc))
            raise So1ClientError(
                "wegame fallback query failed: " + _safe_error_text(exc)
            ) from None

        basic = raw.get("basic")
        ranked = raw.get("ranked")
        history = raw.get("history")
        if (
            not isinstance(basic, dict)
            or not isinstance(ranked, dict)
            or not isinstance(history, list)
        ):
            raise So1ClientError("wegame fallback returned an invalid payload")
        return {
            LEGACY_BASIC_URL: {"success": True, "data": _mark_wegame_basic(basic)},
            LEGACY_RANKED_URL: {"success": True, "data": ranked},
            LEGACY_HISTORY_URL: {"success": True, "data": history},
        }

    async def query_profile(
        self,
        summoner_name: str,
        region_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            data = await asyncio.to_thread(
                self.gateway.basic, summoner_name, region_name
            )
        except Exception as exc:
            logger.warning("wegame fallback profile failed: %s", _safe_error_text(exc))
            raise So1ClientError(
                "wegame fallback profile failed: " + _safe_error_text(exc)
            ) from None
        basic = data.get("basic")
        if not isinstance(basic, dict):
            raise So1ClientError("wegame fallback returned an invalid profile")
        return _mark_wegame_basic(basic)


class HybridSo1Client:
    """Try the primary So1 provider, then the WeGame battle gateway."""

    def __init__(
        self,
        primary: Any,
        fallback: WeGameSo1Adapter,
        *,
        fallback_timeout: float = 45.0,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self._fallback_timeout = max(0.05, float(fallback_timeout))

    def __getattr__(self, name: str) -> Any:
        # Preserve the primary client's readiness checks, browser methods,
        # account pool attributes and transport identity.
        return getattr(self.primary, name)

    def _fallback_failed(self, exc: Exception, primary_error: Exception) -> So1ClientError:
        logger.warning(
            "wegame fallback also failed (%s; primary=%s)",
            _safe_error_text(exc),
            type(primary_error).__name__,
        )
        if isinstance(exc, So1ClientError):
            return exc
        return So1ClientError(
            "so1 and wegame fallback both failed: "
            f"{type(primary_error).__name__}/{type(exc).__name__}"
        )

    async def query_summoner(
        self,
        summoner_name: str,
        region_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        primary_error: Optional[Exception] = None
        try:
            raw = await self.primary.query_summoner(summoner_name, region_name)
            if _legacy_raw_usable(raw):
                return raw
            primary_error = So1ClientError("so1 returned an unusable battle payload")
            logger.info("so1 battle query returned unusable payload; trying wegame fallback")
        except Exception as exc:
            primary_error = exc
            logger.info(
                "so1 battle query failed (%s); trying wegame fallback",
                type(exc).__name__,
            )

        try:
            started = time.monotonic()
            raw = await asyncio.wait_for(
                self.fallback.query_summoner(summoner_name, region_name),
                timeout=self._fallback_timeout,
            )
            logger.info(
                "wegame fallback battle query succeeded in %.0fms",
                (time.monotonic() - started) * 1000,
            )
            return raw
        except Exception as exc:
            raise self._fallback_failed(exc, primary_error) from None

    async def query_profile(
        self,
        summoner_name: str,
        region_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        primary_error: Optional[Exception] = None
        try:
            primary_profile = getattr(self.primary, "query_profile", None)
            if callable(primary_profile):
                basic = await primary_profile(summoner_name, region_name=region_name)
            else:
                raw = await self.primary.query_summoner(
                    summoner_name, region_name=region_name
                )
                basic = _legacy_basic_from_raw(raw)
            if isinstance(basic, dict):
                return basic
            primary_error = So1ClientError("so1 returned an unusable profile payload")
            logger.info("so1 profile query returned unusable payload; trying wegame fallback")
        except Exception as exc:
            primary_error = exc
            logger.info(
                "so1 profile query failed (%s); trying wegame fallback",
                type(exc).__name__,
            )

        try:
            started = time.monotonic()
            basic = await asyncio.wait_for(
                self.fallback.query_profile(summoner_name, region_name),
                timeout=self._fallback_timeout,
            )
            logger.info(
                "wegame fallback profile query succeeded in %.0fms",
                (time.monotonic() - started) * 1000,
            )
            return basic
        except Exception as exc:
            raise self._fallback_failed(exc, primary_error) from None


def wrap_so1_with_wegame_fallback(
    primary: Any,
    *,
    gateway_url: str = "",
    gateway_token: str = "",
    gateway_timeout: float = 60.0,
    fallback_timeout: float = 45.0,
) -> Any:
    """Return primary unchanged unless a WeGame gateway URL is configured."""
    url = str(gateway_url or "").strip()
    if not url:
        return primary

    gateway = WeGameGatewayClient(url, token=gateway_token, timeout=gateway_timeout)
    adapter = WeGameSo1Adapter(gateway)
    logger.info("wegame battle fallback enabled for so1 battle queries")
    return HybridSo1Client(primary, adapter, fallback_timeout=fallback_timeout)


__all__ = [
    "HybridSo1Client",
    "LEGACY_BASIC_URL",
    "LEGACY_HISTORY_URL",
    "LEGACY_RANKED_URL",
    "WEGAME_PROVIDER_FIELD",
    "WEGAME_PROVIDER_VALUE",
    "WeGameGatewayClient",
    "WeGameGatewayError",
    "WeGameSo1Adapter",
    "wrap_so1_with_wegame_fallback",
]
