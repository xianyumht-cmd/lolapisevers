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
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, Optional

import requests

from so1_client import (
    LEGACY_BASIC_URL,
    LEGACY_HISTORY_URL,
    So1Client,
    So1ClientError,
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
        self._http_sessions: Dict[str, requests.Session] = {}
        self._login_at: Dict[str, float] = {}
        self._http_locks: Dict[str, asyncio.Lock] = {}
        self._session_dir = os.path.dirname(os.path.abspath(__file__))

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
        return None

    async def close_browser(self):
        for s in self._http_sessions.values():
            try:
                s.close()
            except Exception:
                pass
        self._http_sessions.clear()
        self.logger.info("So1PureClient closed")

    # ---------- cookie 持久化 ----------
    def _cookie_file(self, acc: Dict[str, str]) -> str:
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in acc["username"])
        return os.path.join(self._session_dir, f".so1_http_{safe}.json")

    def _load_cookie(self, sess: requests.Session, acc: Dict[str, str]) -> bool:
        path = self._cookie_file(acc)
        if not os.path.exists(path):
            return False
        try:
            data = json.load(open(path, encoding="utf-8"))
            for c in data.get("cookies", []):
                sess.cookies.set(c.get("name"), c.get("value"),
                                 domain=c.get("domain"), path=c.get("path", "/"))
            return True
        except Exception:
            return False

    def _save_cookie(self, sess: requests.Session, acc: Dict[str, str]) -> None:
        path = self._cookie_file(acc)
        try:
            data = {
                "saved_at": time.time(),
                "cookies": [{"name": c.name, "value": c.value,
                             "domain": c.domain, "path": c.path}
                            for c in sess.cookies],
            }
            json.dump(data, open(path, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=2)
        except Exception as exc:
            self.logger.debug("save cookie failed: %s", exc)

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
        try:
            return r.json()
        except Exception:
            raise So1ClientError("so1 non-json response") from None

    async def _post(self, sess: requests.Session, path: str,
                    body: Dict[str, Any], sign: bool = True) -> Dict[str, Any]:
        return await asyncio.to_thread(self._post_sync, sess, path, body, sign)

    # ---------- 登录 ----------
    async def _ensure_login(self, acc: Dict[str, str]) -> requests.Session:
        name = acc["username"]
        lock = self._http_locks.setdefault(name, asyncio.Lock())
        async with lock:
            sess = self._http_sessions.get(name)
            if sess is None:
                sess = requests.Session()
                sess.trust_env = False
                sess.headers.update({"User-Agent": _UA})
                self._http_sessions[name] = sess
                if self._load_cookie(sess, acc):
                    self.logger.debug("so1[%s] loaded cached cookie", name)

            # 先验证现有 cookie
            try:
                r = await asyncio.to_thread(
                    sess.get, SO1_API_BASE + "/user/me", timeout=15, verify=True, allow_redirects=False)
                me = r.json()
                if isinstance(me, dict) and me.get("errCode") == "0000":
                    return sess
            except Exception as exc:
                self.logger.debug("so1[%s] cookie check failed: %s", name, exc)

            # 重新登录
            j = await self._post(sess, "/user/login",
                                 {"account": acc["username"],
                                  "password": acc["password"],
                                  "rememberMe": True}, sign=False)
            if not (isinstance(j, dict) and j.get("errCode") == "0000"):
                msg = j.get("message") if isinstance(j, dict) else str(j)[:120]
                raise So1ClientError(f"so1 login failed[{name}]: {msg}")
            self._login_at[name] = time.time()
            self._save_cookie(sess, acc)
            self.logger.info("so1[%s] login succeeded", name)
            return sess

    # ---------- 健康检查（供 /readyz 使用） ----------
    async def check_readiness(self, ttl_seconds: float = 30.0) -> Dict[str, Any]:
        """
        契约与 So1Client.check_readiness 一致：
            {"browser_up": bool, "session_authenticated": bool, "reason": str}
        纯 HTTP 模式没有浏览器，browser_up 恒为 True（表示传输层可用），
        真实可用性由 session_authenticated 体现。
        """
        cached_at, cached_ok, cached_reason = self._readiness_cache
        if cached_at and time.monotonic() - cached_at <= max(1.0, float(ttl_seconds)):
            return {
                "browser_up": True,
                "session_authenticated": cached_ok,
                "reason": cached_reason,
            }

        acc = self._active
        authenticated = False
        reason = "unknown"
        try:
            sess = await self._ensure_login(acc)
            r = await asyncio.to_thread(
                sess.get, SO1_API_BASE + "/user/me", timeout=15, verify=True, allow_redirects=False)
            me = r.json()
            authenticated = isinstance(me, dict) and me.get("errCode") == "0000"
            reason = "authenticated" if authenticated else "session_expired_or_challenge"
        except Exception as exc:
            authenticated = False
            reason = type(exc).__name__

        self._readiness_cache = (time.monotonic(), authenticated, reason)
        return {
            "browser_up": True,
            "session_authenticated": authenticated,
            "reason": reason,
        }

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
            raise So1ClientError(
                f"so1 server_info failed[{acc['username']}]: "
                f"{(server or {}).get('errCode') if isinstance(server, dict) else server}")

        # overview 与 match_analysis 并行
        overview_task = self._post(sess, "/league/player/overview",
                                   {"serverId": server_id, "puuid": puuid})
        match_task = self._post(sess, "/league/player/match_analysis",
                                {"serverId": server_id, "puuid": puuid,
                                 "page": 1, "size": 15, "tag": -1})
        overview, match_analysis = await asyncio.gather(
            overview_task, match_task, return_exceptions=True)

        if isinstance(overview, Exception):
            overview = {"errCode": "ERR_OVERVIEW", "message": str(overview)[:120]}
        if isinstance(match_analysis, Exception):
            match_analysis = {"errCode": "ERR_MATCH", "message": str(match_analysis)[:120]}

        responses = {
            "server_info": self._unwrap_new_response(server),
            "overview": self._unwrap_new_response(overview),
            "match_analysis": self._unwrap_new_response(match_analysis),
        }
        raw = self._build_legacy_payload(responses)

        if not raw[LEGACY_BASIC_URL].get("success"):
            raise So1ClientError(
                self._extract_response_error(raw[LEGACY_BASIC_URL]) or "so1 player lookup failed")
        if not raw[LEGACY_HISTORY_URL].get("success"):
            raise So1ClientError(
                self._extract_response_error(raw[LEGACY_HISTORY_URL]) or "so1 match history lookup failed")
        return raw

    async def query_summoner(self, summoner_name: str,
                             region_name: Optional[str] = None) -> Dict[str, Any]:
        """与 So1Client.query_summoner 签名一致；内部走纯 HTTP + 账号轮换。"""
        async with self._query_semaphore:
            attempts = max(len(self._accounts), 1)
            tried: list[str] = []
            last_error = ""
            for _ in range(attempts):
                acc = self._next_account()
                if acc["username"] in tried:
                    continue
                tried.append(acc["username"])
                self._activate_account(acc)
                t0 = time.time()
                try:
                    raw = await self._query_with_account(acc, summoner_name)
                    dt = (time.time() - t0) * 1000
                    self.logger.info("so1[%s] query ok in %.0fms: %s",
                                     acc["username"], dt, summoner_name)
                    return raw
                except So1ClientError as exc:
                    last_error = f"{acc['username']}: {exc}"
                    self.logger.warning("so1[%s] query failed: %s", acc["username"], exc)
                    # 登录态可能失效，清掉缓存下次重登
                    self._http_sessions.pop(acc["username"], None)
                    continue
                except Exception as exc:
                    last_error = f"{acc['username']}: {type(exc).__name__}: {exc}"
                    self.logger.exception("so1[%s] query exception", acc["username"])
                    self._http_sessions.pop(acc["username"], None)
                    continue
            raise So1ClientError(
                f"so1 query failed on all {len(tried)} account(s): {last_error}")
