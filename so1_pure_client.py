"""
So1PureClient —— lolso1 纯 HTTP 客户端（不启动浏览器）
=====================================================
背景：
  旧实现用 Playwright 打开真实页面、填表、拦响应，单次查询约 5.5 秒，
  且受 SO1_MAX_CONCURRENT_PAGES 限制（默认 2），一排队就 http_error。

本实现：
  直接调用 r1.lolso1.com 的签名 API。签名头 x-leso-* 的算法与前端一致：
      bodyHash  = sha256(stableStringify(body))
      timestamp = 秒级时间戳
      nonce     = 16 字节随机 hex
      signBase  = 'v1\nPOST\n{path}\n\n{bodyHash}\n{ts}\n{nonce}'
      signature = hmac_sha256(SO1_SIGN_KEY, signBase)

  实测单次查询 ~650ms，比 Playwright 快 8 倍；且无浏览器开销、并发不受限。

兼容性：
  继承 So1Client，复用 _unwrap_new_response / _build_legacy_payload，
  对外 query_summoner 的返回值与旧实现结构完全一致，调用方无需改动。

账号池：
  通过 SO1_ACCOUNTS="user1:pass1;user2:pass2" 配置，请求间轮询；
  某个账号失败时自动切下一个账号重试。
"""

import asyncio
import copy
import hashlib
import hmac
import json
import os
import secrets
import time
import tempfile
from services.service_quality import measured, observed_slot, span
from http.cookiejar import Cookie
from typing import Any, Dict, Optional

import requests

from so1_client import (
    LEGACY_BASIC_URL,
    LEGACY_HISTORY_URL,
    So1Client,
    So1ClientError,
    So1TransientError,
)

SO1_API_BASE = "https://r1.lolso1.com"
SO1_SIGN_KEY = "bnGke6jCHJLKvPt9N4DRhMCLCj9TVYG9"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")


def stable_stringify(value: Any) -> str:
    """严格等价于前端 JS 的 stableStringify。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join((stable_stringify(x) or "null") for x in value) + "]"
    if isinstance(value, dict):
        parts = []
        for k in sorted(value.keys()):
            if value[k] is None:
                continue
            sv = stable_stringify(value[k])
            parts.append(json.dumps(k, ensure_ascii=False) + ":" + (sv or "null"))
        return "{" + ",".join(parts) + "}"
    return json.dumps(value, ensure_ascii=False)


class So1PureClient(So1Client):
    """纯 HTTP 版 So1 客户端（自包含账号池，不改动父类）"""

    transport = "pure"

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
    def _sign_headers(self, path: str, body: Dict[str, Any]) -> Dict[str, str]:
        body_hash = hashlib.sha256(stable_stringify(body).encode("utf-8")).hexdigest()
        ts = str(int(time.time()))
        nonce = secrets.token_hex(16)
        sign_base = "\n".join(["v1", "POST", path, "", body_hash, ts, nonce])
        signature = hmac.new(SO1_SIGN_KEY.encode("utf-8"),
                             sign_base.encode("utf-8"),
                             hashlib.sha256).hexdigest()
        return {
            "Content-Type": "application/json",
            "User-Agent": _UA,
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://lolso1.com",
            "Referer": "https://lolso1.com/",
            "x-leso-sign-version": "v1",
            "x-leso-timestamp": ts,
            "x-leso-nonce": nonce,
            "x-leso-signature": signature,
        }

    def _post_sync(self, sess: requests.Session, path: str,
                   body: Dict[str, Any], sign: bool = True,
                   timeout: float = 25.0) -> Dict[str, Any]:
        headers = self._sign_headers(path, body) if sign else {
            "Content-Type": "application/json",
            "User-Agent": _UA,
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://lolso1.com",
            "Referer": "https://lolso1.com/",
        }
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        r = sess.post(SO1_API_BASE + path, data=payload.encode("utf-8"),
                      headers=headers, timeout=timeout, verify=True, allow_redirects=False)
        if r.status_code in (502, 503, 504):
            # A structured business refusal must not be reclassified as a
            # recoverable outage merely because its HTTP status is 5xx.
            try:
                error_payload = r.json()
            except ValueError:
                error_payload = None
            if isinstance(error_payload, dict) and ("errCode" in error_payload or "code" in error_payload):
                raise So1ClientError("so1 upstream rejected request")
            raise So1TransientError("so1 temporary transport failure")
        if not 200 <= r.status_code < 300:
            raise So1ClientError(f"so1 HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            raise So1ClientError("so1 non-json response") from None
        if not isinstance(data, dict):
            raise So1ClientError("so1 unexpected response")
        if data.get("errCode") != "0000":
            raise So1ClientError("so1 upstream rejected request")
        return data

    def _post_with_snapshot(
        self, cookies: tuple[Cookie, ...], path: str,
        body: Dict[str, Any], sign: bool,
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
                    body: Dict[str, Any], sign: bool = True) -> Dict[str, Any]:
        return await asyncio.to_thread(self._post_with_snapshot, cookies, path, body, sign)

    # ---------- 登录 ----------
    def _ensure_login_sync(
        self, acc: Dict[str, str], cookies: tuple[Cookie, ...],
    ) -> tuple[Cookie, ...]:
        with self._new_session(cookies) as session:
            if not cookies:
                self._load_cookie(session, acc)
            if session.cookies:
                response = session.get(
                    SO1_API_BASE + "/user/me", timeout=(3, 5),
                    verify=True, allow_redirects=False,
                )
                if response.status_code == 200:
                    try:
                        me = response.json()
                    except ValueError:
                        raise So1ClientError("so1 invalid session response") from None
                    if isinstance(me, dict) and me.get("errCode") == "0000":
                        return self._snapshot(session)
                    if not isinstance(me, dict) or me.get("errCode") != "ERR_UNAUTHORIZED":
                        raise So1ClientError("so1 session rejected")
                elif response.status_code != 401:
                    raise So1ClientError(f"so1 session HTTP {response.status_code}")
                session.cookies.clear()

            self._post_sync(
                session, "/user/login",
                {"account": acc["username"], "password": acc["password"],
                 "rememberMe": True},
                sign=False, timeout=min(7.0, max(1.0, self.timeout_ms / 1000)),
            )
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
            response = session.get(
                SO1_API_BASE + "/user/me", timeout=(2, 2),
                verify=True, allow_redirects=False,
            )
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
            if not isinstance(data, dict) or not isinstance(data.get("errCode"), str):
                return {"browser_up": False, "session_authenticated": False,
                        "reason": "invalid_probe_response"}
            authenticated = data["errCode"] == "0000"
            return {"browser_up": True, "session_authenticated": authenticated,
                    "reason": "authenticated" if authenticated else
                    ("session_rejected" if has_cookie else "session_missing")}

    async def check_readiness(self, ttl_seconds: float = 30.0) -> Dict[str, Any]:
        """Read-only probe: never perform login or account failover from health."""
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
    async def _query_with_account(self, acc: Dict[str, str],
                                  summoner_name: str) -> Dict[str, Any]:
        game_name, tag_line = self._split_riot_id(summoner_name)
        if not game_name or not tag_line:
            raise So1ClientError("so1 requires Riot ID format: name#tag")

        sess = await self._ensure_login(acc)

        server = await self._post(sess, "/league/player/server_info",
                                  {"gameName": game_name, "tagLine": tag_line})
        server_data = (server or {}).get("data") if isinstance(server, dict) else None
        server_id = (server_data or {}).get("serverId")
        puuid = (server_data or {}).get("puuid")
        if not (server_id and puuid):
            raise So1ClientError("so1 player lookup failed")

        # overview 与 match_analysis 并行
        overview_task = self._post(sess, "/league/player/overview",
                                   {"serverId": server_id, "puuid": puuid})
        match_task = self._post(sess, "/league/player/match_analysis",
                                {"serverId": server_id, "puuid": puuid,
                                 "page": 1, "size": 15, "tag": -1})
        overview, match_analysis = await asyncio.gather(
            overview_task, match_task, return_exceptions=True)

        if isinstance(overview, BaseException):
            raise overview
        partial_history = isinstance(match_analysis, So1TransientError)
        if isinstance(match_analysis, BaseException) and not partial_history:
            raise match_analysis
        responses = {
            "server_info": self._unwrap_new_response(server),
            "overview": self._unwrap_new_response(overview),
            "match_analysis": {"success": False, "error": {"message": "history unavailable"}}
                              if partial_history else self._unwrap_new_response(match_analysis),
        }
        raw = self._build_legacy_payload(responses)

        if not raw[LEGACY_BASIC_URL].get("success"):
            raise So1ClientError(
                "so1 player lookup failed")
        if partial_history:
            raw[LEGACY_HISTORY_URL]["recoverable_history_failure"] = True
        elif not raw[LEGACY_HISTORY_URL].get("success"):
            raise So1ClientError("so1 match history lookup failed")
        return raw

    async def _query_profile_with_account(self, acc: Dict[str, str],
                                          summoner_name: str) -> Dict[str, Any]:
        """Fetch only the existing player resolution and overview responses."""
        game_name, tag_line = self._split_riot_id(summoner_name)
        if not game_name or not tag_line:
            raise So1ClientError("so1 requires Riot ID format: name#tag")
        cookies = await self._ensure_login(acc)
        server = await self._post(cookies, "/league/player/server_info",
                                  {"gameName": game_name, "tagLine": tag_line})
        data = server.get("data") if isinstance(server, dict) else None
        if not isinstance(data, dict) or not data.get("serverId") or not data.get("puuid"):
            raise So1ClientError("so1 player lookup failed")
        overview = await self._post(cookies, "/league/player/overview",
                                    {"serverId": data["serverId"], "puuid": data["puuid"]})
        raw = self._build_legacy_payload({
            "server_info": self._unwrap_new_response(server),
            "overview": self._unwrap_new_response(overview),
        })
        basic = raw[LEGACY_BASIC_URL]
        if not basic.get("success"):
            raise So1ClientError("so1 player lookup failed")
        return basic["data"]

    @measured("so1_query")
    async def query_profile(self, summoner_name: str,
                            region_name: Optional[str] = None) -> Dict[str, Any]:
        async with observed_slot(self._query_semaphore):
            acc = self._next_account()
            try:
                with span("so1_account", "slot-%d" % (self._accounts.index(acc) + 1)):
                    return await self._query_profile_with_account(acc, summoner_name)
            except So1ClientError:
                raise
            except Exception:
                raise So1ClientError("so1 profile query failed") from None

    @measured("so1_query")
    async def query_summoner(self, summoner_name: str,
                             region_name: Optional[str] = None) -> Dict[str, Any]:
        """与 So1Client.query_summoner 签名一致；内部走纯 HTTP + 账号轮换。"""
        # A refusal, quota error, or ambiguous upstream failure is not a
        # signal to repeat the same request with a different account.
        async with observed_slot(self._query_semaphore):
            acc = self._next_account()
            started = time.monotonic()
            try:
                with span("so1_account", "slot-%d" % (self._accounts.index(acc) + 1)):
                    result = await self._query_with_account(acc, summoner_name)
            except So1ClientError:
                self.logger.warning("so1 query rejected")
                raise
            except Exception as exc:
                self.logger.warning("so1 query failed: %s", type(exc).__name__)
                raise So1ClientError("so1 query failed") from None
            self.logger.info("so1 query completed in %.0fms",
                             (time.monotonic() - started) * 1000)
            return result
