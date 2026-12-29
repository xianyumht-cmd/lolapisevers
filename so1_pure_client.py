"""
So1PureClient —— lolso1 纯 HTTP 客户端（不启动浏览器）
=====================================================

2026-12-29 上游接口迁移：
  旧的 /user/login、/user/me、/league/player/* 签名接口已下线（全部 404）。
  新接口位于 r1.lolso1.com/api/*，使用标准 Cookie 会话（__Secure-so1.session_token）：
    POST /api/sessions                    {"account","password","rememberMe"} -> 用户对象
    GET  /api/users/me                    -> 当前用户对象；未登录 401
    POST /api/league/players/resolve       {"gameName","tagLine"} -> puuid + candidates
    POST /api/league/players/report        {serverId, puuid, gameMode, page, pageSize,
                                            timezone, forceRefresh} -> report
    GET  /api/subscriptions?projectCode=league -> 会员/额度状态

  新 API 不再要求 x-leso-sign-* 签名头，错误统一为：
    {"error": {"code": "...", "message": "..."}}

兼容性：
  对外 query_summoner() 仍返回旧的三段 legacy raw payload（basic / ranked / history）。
  新 report 模型在 build_legacy_payload_from_report() 中转换为既有下游模型，
  后续 consume_cross_raw / validate_battle_identity / build_battle_pretty 无需改动。

账号池：
  通过 SO1_ACCOUNTS="user1:pass1;user2:pass2" 配置，请求间轮询。
  账号级拒绝（会员过期、免费额度耗尽、凭据失效）会冷却该账号并切换下一个账号；
  全局上游拒绝（league_invalid_result / league_reauthorize 等）不会轮换账号重试。
"""

import asyncio
import copy
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from http.cookiejar import Cookie
from typing import Any, Dict, Optional

import requests

from services.service_quality import measured, observed_slot, span
from so1_client import (
    LEGACY_BASIC_URL,
    So1Client,
    So1ClientError,
    So1TransientError,
    build_basic_from_resolve,
    build_legacy_payload_from_report,
    select_so1_candidate,
)

SO1_API_BASE = "https://r1.lolso1.com"
API_SESSIONS = "/api/sessions"
API_ME = "/api/users/me"
API_RESOLVE = "/api/league/players/resolve"
API_REPORT = "/api/league/players/report"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")
_BROWSER_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://lolso1.com",
    "Referer": "https://lolso1.com/",
    "Content-Type": "application/json",
}


class So1PureClient(So1Client):
    """纯 HTTP 版 So1 客户端（自包含账号池，不改动父类）"""

    transport = "pure"
    ACCOUNT_REJECTION_CODES = {
        "membership_expired",
        "quota_exhausted",
        "insufficient_quota",
        "free_quota_exhausted",
        "invalid_credentials",
        "account_disabled",
        "account_banned",
    }
    ACCOUNT_COOLDOWN_SECONDS = 900.0

    def __init__(self, username: str, password: str,
                 headless: bool = True, timeout_ms: int = 15000) -> None:
        super().__init__(username, password, headless=headless, timeout_ms=timeout_ms)

        # ---------- 账号池（由本类自己管理，父类无需改动） ----------
        # SO1_ACCOUNTS="user1:pass1;user2:pass2"
        raw: list[tuple[str, str]] = []
        env_accounts = (os.getenv("SO1_ACCOUNTS") or "").strip()
        if env_accounts:
            for item in env_accounts.split(";"):
                item = item.strip()
                if not item:
                    continue
                if ":" in item:
                    u, p = item.split(":", 1)
                elif "," in item:
                    u, p = item.split(",", 1)
                else:
                    continue
                u, p = u.strip(), p.strip()
                if u and p:
                    raw.append((u, p))
        if not raw:
            raw = [(username, password)]

        self._accounts: list[Dict[str, str]] = [
            {"username": u, "password": p} for (u, p) in raw
        ]
        self._account_rr = 0
        self._active = self._accounts[0]
        self.username = self._active["username"]
        self.password = self._active["password"]
        self._account_cooldown_until: Dict[str, float] = {}

        # 每账号一个 requests.Session（保存 cookie）
        self._cookie_snapshots: Dict[str, tuple[Cookie, ...]] = {}
        self._http_locks: Dict[str, asyncio.Lock] = {}
        self._session_dir = os.path.dirname(os.path.abspath(__file__))
        self._probe_lock = asyncio.Lock()
        self._pure_readiness_cache: tuple[float, Dict[str, Any]] = (0.0, {})

        self.logger.info(
            "So1PureClient initialized, account_count=%s, max_concurrent=%s",
            len(self._accounts), self._max_concurrent_pages)

    # ---------- 账号池辅助（自包含） ----------
    def _activate_account(self, acc: Dict[str, str]) -> None:
        self._active = acc
        self.username = acc["username"]
        self.password = acc["password"]

    def _next_account(self) -> Dict[str, str]:
        if len(self._accounts) == 1:
            return self._accounts[0]
        acc = self._accounts[self._account_rr % len(self._accounts)]
        self._account_rr = (self._account_rr + 1) % len(self._accounts)
        return acc

    def _ordered_accounts(self) -> list[Dict[str, str]]:
        n = len(self._accounts)
        start = self._account_rr % n
        self._account_rr = (start + 1) % n
        return [self._accounts[(start + i) % n] for i in range(n)]

    def _account_available(self, acc: Dict[str, str]) -> bool:
        return float(self._account_cooldown_until.get(acc["username"], 0.0)) <= time.monotonic()

    def _mark_account_unavailable(self, acc: Dict[str, str], code: str = "") -> None:
        seconds = self.ACCOUNT_COOLDOWN_SECONDS
        if code in {
            "membership_expired", "quota_exhausted", "insufficient_quota",
            "free_quota_exhausted",
        }:
            # The free daily quota resets at 16:00 UTC (00:00 Asia/Shanghai).
            now_utc = datetime.now(timezone.utc)
            reset = now_utc.replace(hour=16, minute=0, second=0, microsecond=0)
            if reset <= now_utc:
                reset += timedelta(days=1)
            seconds = max(300.0, (reset - now_utc).total_seconds() + 120.0)
        elif code == "invalid_credentials":
            seconds = 86_400.0
        self._account_cooldown_until[acc["username"]] = time.monotonic() + seconds

    async def _run_with_accounts(self, operation, *args):
        last_error: Optional[So1ClientError] = None
        attempted = False
        for acc in self._ordered_accounts():
            if not self._account_available(acc):
                continue
            attempted = True
            try:
                return await operation(acc, *args)
            except So1ClientError as exc:
                if exc.code in self.ACCOUNT_REJECTION_CODES:
                    self.logger.warning(
                        "so1 account unavailable user=%s code=%s",
                        acc["username"], exc.code or "unknown",
                    )
                    self._mark_account_unavailable(acc, exc.code)
                    last_error = exc
                    continue
                raise
        if last_error is not None:
            raise last_error
        if not attempted:
            raise So1ClientError("so1 account pool is cooling down")
        raise So1ClientError("so1 account pool is unavailable")

    def account_pool_info(self) -> Dict[str, Any]:
        return {
            "size": len(self._accounts),
            "active": self._active["username"],
            "accounts": [a["username"] for a in self._accounts],
        }

    # ---------- 浏览器接口空实现（调用方可能仍会调） ----------
    async def init_browser(self):
        # Called by application startup, not the health endpoint. A configured
        # session may be restored once; rejection remains visible as not ready.
        acc = self._accounts[0]
        if not acc["username"] or not acc["password"]:
            return
        try:
            await asyncio.wait_for(self._ensure_login(acc), timeout=10.0)
        except Exception as exc:
            self.logger.warning("so1 startup session unavailable: %s", type(exc).__name__)

    async def bootstrap_manual_login(self, wait_seconds: int = 180) -> None:
        # The existing administrator action must initialize the selected
        # transport, not report success for an unrelated browser-state file.
        acc = self._accounts[0]
        if not acc["username"] or not acc["password"]:
            raise So1ClientError("so1 session credentials are not configured")
        try:
            await asyncio.wait_for(
                self._ensure_login(acc), timeout=min(max(1, wait_seconds), 10),
            )
        except Exception:
            raise So1ClientError("so1 session initialization failed") from None

    async def close_browser(self):
        self._cookie_snapshots.clear()
        self._pure_readiness_cache = (0.0, {})

    @staticmethod
    def _new_session(cookies: tuple[Cookie, ...] = ()) -> requests.Session:
        session = requests.Session()
        session.trust_env = False
        session.headers.update({"User-Agent": _UA})
        for cookie in cookies:
            session.cookies.set_cookie(copy.deepcopy(cookie))
        return session

    @staticmethod
    def _snapshot(session: requests.Session) -> tuple[Cookie, ...]:
        return tuple(copy.deepcopy(cookie) for cookie in session.cookies)

    # ---------- cookie 持久化 ----------
    def _cookie_file(self, acc: Dict[str, str]) -> str:
        key = hashlib.sha256(acc["username"].encode("utf-8")).hexdigest()
        return os.path.join(self._session_dir, f".so1_http_{key}.json")

    def _load_cookie(self, session: requests.Session, acc: Dict[str, str]) -> bool:
        try:
            with open(self._cookie_file(acc), encoding="utf-8") as stream:
                data = json.load(stream)
            for item in data["cookies"]:
                session.cookies.set(
                    item["name"], item["value"], domain=item["domain"],
                    path=item["path"], secure=bool(item.get("secure", True)),
                    expires=item.get("expires"),
                )
            return bool(session.cookies)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            session.cookies.clear()
            return False

    def _save_cookie(self, cookies: tuple[Cookie, ...], acc: Dict[str, str]) -> None:
        tmp_path = None
        try:
            data = {
                "saved_at": time.time(),
                "cookies": [
                    {"name": c.name, "value": c.value, "domain": c.domain,
                     "path": c.path, "secure": c.secure, "expires": c.expires}
                    for c in cookies
                ],
            }
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._session_dir,
                prefix=".so1_http_", suffix=".tmp", delete=False,
            ) as stream:
                tmp_path = stream.name
                json.dump(data, stream, ensure_ascii=False)
            os.replace(tmp_path, self._cookie_file(acc))
        except OSError as exc:
            self.logger.warning("so1 cookie save failed: %s", type(exc).__name__)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    # ---------- HTTP 原语 ----------
    @staticmethod
    def _structured_error(data: Any) -> Optional[tuple[str, str]]:
        if not isinstance(data, dict):
            return None
        error = data.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or "").strip()
            message = str(error.get("message") or "").strip()
            if code or message:
                return code, message
        err_code = data.get("errCode")
        if err_code not in (None, "0000", "0", 0):
            return str(err_code), str(data.get("message") or "").strip()
        return None

    def _post_sync(self, sess: requests.Session, path: str,
                   body: Dict[str, Any], sign: bool = False,
                   timeout: float = 25.0) -> Dict[str, Any]:
        # The new /api/* endpoints authenticate with the session cookie and do
        # not use the retired x-leso-sign-* headers. Keep the sign argument for
        # call-site/test compatibility only.
        headers = {"Content-Type": "application/json", "User-Agent": _UA}
        headers.update({k: v for k, v in _BROWSER_HEADERS.items() if k != "Content-Type"})
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        r = sess.post(SO1_API_BASE + path, data=payload.encode("utf-8"),
                      headers=headers, timeout=timeout, verify=True, allow_redirects=False)
        status = r.status_code
        parsed: Any = None
        try:
            parsed = r.json()
        except ValueError:
            parsed = None
        if status in (502, 503, 504):
            # A structured business refusal must not be reclassified as a
            # recoverable outage merely because its HTTP status is 5xx.
            structured = self._structured_error(parsed)
            if structured is not None:
                code, _message = structured
                raise So1ClientError(
                    f"so1 upstream rejected request ({code or 'structured'})",
                    code=code, status_code=status,
                )
            raise So1TransientError("so1 temporary transport failure")
        if not 200 <= status < 300:
            structured = self._structured_error(parsed)
            code = structured[0] if structured is not None else ""
            message = f"so1 HTTP {status}" + (f" ({code})" if code else "")
            raise So1ClientError(message, code=code, status_code=status)
        if not isinstance(parsed, dict):
            raise So1ClientError("so1 unexpected response", status_code=status)
        structured = self._structured_error(parsed)
        if structured is not None:
            code, _message = structured
            raise So1ClientError(
                f"so1 upstream rejected request ({code or 'structured'})",
                code=code, status_code=status,
            )
        return parsed

    def _post_with_snapshot(
        self, cookies: tuple[Cookie, ...], path: str,
        body: Dict[str, Any], sign: bool = False,
    ) -> Dict[str, Any]:
        with self._new_session(cookies) as session:
            try:
                return self._post_sync(session, path, body, sign)
            except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
                raise So1ClientError("so1 transport verification failed") from None
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                raise So1TransientError("so1 temporary transport failure") from None

    @measured("upstream")
    async def _post(self, cookies: tuple[Cookie, ...], path: str,
                    body: Dict[str, Any], sign: bool = False) -> Dict[str, Any]:
        return await asyncio.to_thread(self._post_with_snapshot, cookies, path, body, sign)

    # ---------- 登录 ----------
    def _ensure_login_sync(
        self, acc: Dict[str, str], cookies: tuple[Cookie, ...],
    ) -> tuple[Cookie, ...]:
        with self._new_session(cookies) as session:
            if not cookies:
                self._load_cookie(session, acc)
            if session.cookies:
                try:
                    response = session.get(
                        SO1_API_BASE + API_ME, timeout=(3, 5), verify=True,
                        allow_redirects=False,
                    )
                except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                    raise So1TransientError("so1 session check temporary transport failure") from None
                except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
                    raise So1ClientError("so1 transport verification failed") from None
                if response.status_code == 200:
                    try:
                        me = response.json()
                    except ValueError:
                        raise So1ClientError("so1 invalid session response") from None
                    if (isinstance(me, dict) and not self._structured_error(me)
                            and (me.get("username") or me.get("id"))):
                        return self._snapshot(session)
                    raise So1ClientError("so1 session rejected")
                if response.status_code != 401:
                    raise So1ClientError(
                        f"so1 session HTTP {response.status_code}",
                        status_code=response.status_code,
                    )
                session.cookies.clear()

            payload = self._post_sync(
                session, API_SESSIONS,
                {"account": acc["username"], "password": acc["password"], "rememberMe": True},
                timeout=min(7.0, max(1.0, self.timeout_ms / 1000)),
            )
            if not (isinstance(payload, dict) and (payload.get("username") or payload.get("id"))):
                raise So1ClientError("so1 login failed")
            result = self._snapshot(session)
            if not result:
                raise So1ClientError("so1 login did not establish a session")
            return result

    @measured("so1_auth")
    async def _ensure_login(self, acc: Dict[str, str]) -> tuple[Cookie, ...]:
        name = acc["username"]
        lock = self._http_locks.setdefault(name, asyncio.Lock())
        async with lock:
            previous = self._cookie_snapshots.get(name, ())
            cookies = await asyncio.to_thread(self._ensure_login_sync, acc, previous)
            self._cookie_snapshots[name] = cookies
            if not previous or cookies != previous:
                self._save_cookie(cookies, acc)
            self._pure_readiness_cache = (0.0, {})
            return cookies

    # ---------- 健康检查（供 /readyz 使用） ----------
    def _probe_sync(
        self, acc: Dict[str, str], cookies: tuple[Cookie, ...],
    ) -> Dict[str, Any]:
        with self._new_session(cookies) as session:
            if not cookies:
                self._load_cookie(session, acc)
            has_cookie = bool(session.cookies)
            try:
                response = session.get(
                    SO1_API_BASE + API_ME, timeout=(2, 2),
                    verify=True, allow_redirects=False,
                )
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                return {"browser_up": False, "session_authenticated": False,
                        "reason": "upstream_unavailable"}
            except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
                return {"browser_up": False, "session_authenticated": False,
                        "reason": "transport_verification_failed"}
            status = response.status_code
            if status in (401, 403, 429):
                reason = {401: "session_expired" if has_cookie else "session_missing",
                          403: "access_rejected", 429: "upstream_rate_limited"}[status]
                return {"browser_up": True, "session_authenticated": False, "reason": reason}
            if status != 200:
                return {"browser_up": False, "session_authenticated": False,
                        "reason": "upstream_unavailable"}
            try:
                data = response.json()
            except ValueError:
                return {"browser_up": False, "session_authenticated": False,
                        "reason": "invalid_probe_response"}
            authenticated = (
                isinstance(data, dict)
                and self._structured_error(data) is None
                and bool(data.get("username") or data.get("id"))
            )
            return {"browser_up": True, "session_authenticated": authenticated,
                    "reason": "authenticated" if authenticated else
                    ("session_rejected" if has_cookie else "session_missing")}

    async def check_readiness(self, ttl_seconds: float = 30.0) -> Dict[str, Any]:
        # Read-only probe: never perform login or account failover from health.
        async with self._probe_lock:
            cached_at, cached = self._pure_readiness_cache
            if cached and time.monotonic() - cached_at <= max(1.0, float(ttl_seconds)):
                return dict(cached)
            acc = self._accounts[0]
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._probe_sync, acc, self._cookie_snapshots.get(acc["username"], ()),
                    ),
                    timeout=5.0,
                )
            except Exception as exc:
                result = {"browser_up": False, "session_authenticated": False,
                          "reason": "probe_timeout" if isinstance(exc, TimeoutError)
                          else type(exc).__name__}
            self._pure_readiness_cache = (time.monotonic(), dict(result))
            return result

    # ---------- 查询 ----------
    async def _resolve_player(self, acc: Dict[str, str], summoner_name: str):
        game_name, tag_line = self._split_riot_id(summoner_name)
        if not game_name or not tag_line:
            raise So1ClientError("so1 requires Riot ID format: name#tag")
        cookies = await self._ensure_login(acc)
        body = {"gameName": game_name, "tagLine": tag_line}
        try:
            resolved = await self._post(cookies, API_RESOLVE, body)
        except So1ClientError as exc:
            if exc.status_code != 401:
                raise
            self._cookie_snapshots.pop(acc["username"], None)
            cookies = await self._ensure_login(acc)
            resolved = await self._post(cookies, API_RESOLVE, body)
        if not isinstance(resolved, dict) or resolved.get("error") or not resolved.get("puuid"):
            raise So1ClientError("so1 player lookup failed")
        return resolved, cookies

    async def _query_with_account(self, acc: Dict[str, str], summoner_name: str,
                                  region_name: Optional[str] = None) -> Dict[str, Any]:
        resolved, cookies = await self._resolve_player(acc, summoner_name)
        candidate = select_so1_candidate(resolved, region_name)
        if not isinstance(candidate, dict):
            raise So1ClientError("so1 player lookup failed")
        server_id = str(candidate.get("serverId") or resolved.get("recommendedServerId") or "").strip()
        if not server_id:
            raise So1ClientError("so1 player lookup failed")
        report_body = {
            "serverId": server_id,
            "puuid": str(resolved.get("puuid") or ""),
            "gameMode": "all",
            "page": 1,
            "pageSize": 20,
            "timezone": "Asia/Shanghai",
            "forceRefresh": False,
        }
        try:
            report_response = await self._post(cookies, API_REPORT, report_body)
        except So1ClientError as exc:
            if exc.status_code != 401:
                raise
            self._cookie_snapshots.pop(acc["username"], None)
            cookies = await self._ensure_login(acc)
            report_response = await self._post(cookies, API_REPORT, report_body)
        if not isinstance(report_response, dict):
            raise So1ClientError("so1 battle report invalid")
        if report_response.get("needsRegionSelection"):
            raise So1ClientError("so1 battle region selection required")
        report = report_response.get("report")
        if not isinstance(report, dict):
            raise So1ClientError("so1 battle report invalid")
        raw = build_legacy_payload_from_report(report, resolved, candidate)
        if not raw.get(LEGACY_BASIC_URL, {}).get("success"):
            raise So1ClientError("so1 player lookup failed")
        return raw

    async def _query_profile_with_account(self, acc: Dict[str, str], summoner_name: str,
                                          region_name: Optional[str] = None) -> Dict[str, Any]:
        resolved, _cookies = await self._resolve_player(acc, summoner_name)
        candidate = select_so1_candidate(resolved, region_name)
        basic = build_basic_from_resolve(resolved, candidate)
        if not isinstance(basic, dict):
            raise So1ClientError("so1 player lookup failed")
        return basic

    @measured("so1_query")
    async def query_profile(self, summoner_name: str,
                            region_name: Optional[str] = None) -> Dict[str, Any]:
        async with observed_slot(self._query_semaphore):
            try:
                result = await self._run_with_accounts(
                    self._query_profile_with_account, summoner_name, region_name)
            except So1ClientError:
                self.logger.warning("so1 profile rejected")
                raise
            except Exception as exc:
                self.logger.warning("so1 profile failed: %s", type(exc).__name__)
                raise So1ClientError("so1 profile failed") from None
            return result

    @measured("so1_query")
    async def query_summoner(self, summoner_name: str,
                             region_name: Optional[str] = None) -> Dict[str, Any]:
        """与旧 So1Client.query_summoner 签名一致；内部走纯 HTTP + 账号池轮换。"""
        async with observed_slot(self._query_semaphore):
            started = time.monotonic()
            try:
                result = await self._run_with_accounts(
                    self._query_with_account, summoner_name, region_name)
            except So1ClientError:
                self.logger.warning("so1 query rejected")
                raise
            except Exception as exc:
                self.logger.warning("so1 query failed: %s", type(exc).__name__)
                raise So1ClientError("so1 query failed") from None
            self.logger.info("so1 query completed in %.0fms",
                             (time.monotonic() - started) * 1000)
            return result
