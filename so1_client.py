import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from services.service_quality import measured, observed_slot
from typing import Any, Dict, Optional

from playwright.async_api import async_playwright, Browser, BrowserContext, Page


class So1ClientError(Exception):
    """Explicit upstream/account rejection (never a retryable transport failure)."""

    def __init__(self, message: str = "", *, code: str = "", status_code: int = 0):
        super().__init__(message)
        self.code = str(code or "")
        self.status_code = int(status_code or 0)


class So1TransientError(So1ClientError):
    """A narrowly identified transport failure, never an access refusal."""


LEGACY_BASIC_URL = "https://ww1.lolso1.com/game-lol/customize-summoner-basic-by-name-region"
LEGACY_RANKED_URL = "https://ww1.lolso1.com/game-lol/origin-summoner-ranked-stats"
LEGACY_HISTORY_URL = "https://ww1.lolso1.com/game-lol/customize-normal-match-history-simplified"


def iso_timestamp_ms(value: Any) -> Optional[int]:
    """Convert the new API's ISO-8601 timestamps (or epoch values) to epoch ms."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        stamp = int(value)
        if stamp <= 0:
            return None
        return stamp if stamp >= 10_000_000_000 else stamp * 1000
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    return None


def _int_value(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def select_so1_candidate(resolve_data: Any, region_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Select the resolved server candidate, honouring an explicit region when given."""
    source = resolve_data if isinstance(resolve_data, dict) else {}
    candidates = [
        candidate for candidate in (source.get("candidates") or [])
        if isinstance(candidate, dict) and str(candidate.get("serverId") or "").strip()
    ]
    if not candidates:
        return None
    region = str(region_name or "").strip().casefold()
    if region:
        for candidate in candidates:
            if region in {
                str(candidate.get("serverId") or "").strip().casefold(),
                str(candidate.get("serverName") or "").strip().casefold(),
            }:
                return candidate
    recommended = str(source.get("recommendedServerId") or "").strip()
    for candidate in candidates:
        if str(candidate.get("serverId") or "").strip() == recommended:
            return candidate
    return candidates[0]


def build_basic_from_resolve(resolve_data: Any, candidate: Any) -> Optional[Dict[str, Any]]:
    source = resolve_data if isinstance(resolve_data, dict) else {}
    selected = candidate if isinstance(candidate, dict) else {}
    puuid = str(source.get("puuid") or "").strip()
    server_id = str(selected.get("serverId") or source.get("recommendedServerId") or "").strip()
    game_name = str(source.get("gameName") or "").strip()
    tag_line = str(source.get("tagLine") or "").strip()
    if not (puuid and server_id and game_name and tag_line):
        return None
    riot_id = str(source.get("riotId") or f"{game_name}#{tag_line}").strip()
    basic: Dict[str, Any] = {
        "puuid": puuid,
        "gameName": game_name,
        "tagLine": tag_line,
        "_resolved_puuid": puuid,
        "_resolved_server_id": server_id,
        "name": riot_id,
        "displayName": riot_id,
        "summonerName": riot_id,
    }
    icon = _int_value(selected.get("profileIconId"))
    if icon is not None:
        basic["profileIconId"] = icon
    level = _int_value(selected.get("level"))
    if level is not None:
        basic["level"] = level
    stamp = iso_timestamp_ms(selected.get("lastGameAt"))
    if stamp is not None:
        basic["lastGameDate"] = stamp
    if isinstance(selected.get("lastGameAt"), str) and selected.get("lastGameAt"):
        basic["lastGameAt"] = selected["lastGameAt"]
    return basic


def _legacy_peer_participant(player: Dict[str, Any]) -> Dict[str, Any]:
    champion_id = _int_value(player.get("championId"))
    return {
        "puuid": str(player.get("puuid") or "").strip(),
        "teamId": _int_value(player.get("teamId")),
        "championID": champion_id,
        "championId": champion_id,
        "championName": str(player.get("championName") or ""),
        "individualPosition": str(player.get("position") or ""),
        "riotIdGameName": str(player.get("gameName") or ""),
        "riotIdTagline": str(player.get("tagLine") or ""),
    }


def _legacy_target_participant(
    roster_player: Dict[str, Any],
    self_obj: Dict[str, Any],
    item: Dict[str, Any],
    target_puuid: str,
) -> Dict[str, Any]:
    target = _legacy_peer_participant(roster_player)
    target["puuid"] = target_puuid
    target["isSelf"] = True
    if not isinstance(self_obj, dict):
        self_obj = {}
    if self_obj:
        team_id = _int_value(self_obj.get("teamId"))
        if team_id is not None:
            target["teamId"] = team_id
        champion_id = _int_value(self_obj.get("championId"))
        if champion_id is not None:
            target["championID"] = champion_id
            target["championId"] = champion_id
        if self_obj.get("championName"):
            target["championName"] = str(self_obj.get("championName"))
        position = str(self_obj.get("position") or roster_player.get("position") or "")
        if position:
            target["individualPosition"] = position
        champ_level = _int_value(self_obj.get("championLevel"))
        if champ_level is not None:
            target["champLevel"] = champ_level
            target["championLevel"] = champ_level
        kda = self_obj.get("kda") if isinstance(self_obj.get("kda"), dict) else {}
        for key in ("kills", "deaths", "assists"):
            value = _int_value(kda.get(key))
            if value is not None:
                target[key] = value
        items = self_obj.get("items") if isinstance(self_obj.get("items"), list) else []
        for index in range(7):
            value = _int_value(items[index]) if index < len(items) else None
            target[f"item{index}"] = value if value is not None else 0
        spells = self_obj.get("summonerSpells") if isinstance(self_obj.get("summonerSpells"), list) else []
        for index, key in enumerate(("spell1Id", "spell2Id")):
            value = _int_value(spells[index]) if index < len(spells) else None
            target[key] = value if value is not None else 0
        runes = self_obj.get("runes") if isinstance(self_obj.get("runes"), dict) else {}
        styles: list[Dict[str, Any]] = []
        primary_tree = _int_value(runes.get("primaryTreeId"))
        keystone = _int_value(runes.get("keystoneId"))
        if primary_tree is not None:
            styles.append({
                "style": primary_tree,
                "selections": ([{"perk": keystone}] if keystone is not None else []),
            })
        secondary_tree = _int_value(runes.get("secondaryTreeId"))
        sub_perks = runes.get("subPerkIds") if isinstance(runes.get("subPerkIds"), list) else []
        if secondary_tree is not None and sub_perks:
            styles.append({
                "style": secondary_tree,
                "selections": [
                    {"perk": perk} for perk in (_int_value(value) for value in sub_perks)
                    if perk is not None
                ],
            })
        if styles:
            target["perks"] = {"styles": styles}
        cs = self_obj.get("cs") if isinstance(self_obj.get("cs"), dict) else {}
        for source_key, target_key in (("minions", "totalMinionsKilled"), ("neutral", "neutralMinionsKilled")):
            value = _int_value(cs.get(source_key))
            if value is not None:
                target[target_key] = value
        damage = self_obj.get("damage") if isinstance(self_obj.get("damage"), dict) else {}
        value = _int_value(damage.get("toChampions"))
        if value is not None:
            target["totalDamageDealtToChampions"] = value
        share = damage.get("share")
        if isinstance(share, (int, float)) and not isinstance(share, bool):
            target["damageShare"] = share
        gold = self_obj.get("gold") if isinstance(self_obj.get("gold"), dict) else {}
        value = _int_value(gold.get("earned"))
        if value is not None:
            target["goldEarned"] = value
        share = gold.get("share")
        if isinstance(share, (int, float)) and not isinstance(share, bool):
            target["goldShare"] = share
        vision = self_obj.get("vision") if isinstance(self_obj.get("vision"), dict) else {}
        value = _int_value(vision.get("score"))
        if value is not None:
            target["visionScore"] = value
        participation = self_obj.get("killParticipation")
        if isinstance(participation, (int, float)) and not isinstance(participation, bool):
            target["killParticipation"] = participation
    if isinstance(item.get("win"), bool):
        target["win"] = item["win"]
    return target


def build_legacy_payload_from_report(
    report: Any,
    resolve_data: Any = None,
    candidate: Any = None,
) -> Dict[str, Any]:
    """Adapt the new /api/league/players/report model to the established raw contract."""
    report_obj = report if isinstance(report, dict) else {}
    resolve_obj = resolve_data if isinstance(resolve_data, dict) else {}
    candidate_obj = candidate if isinstance(candidate, dict) else {}
    profile = report_obj.get("profile") if isinstance(report_obj.get("profile"), dict) else {}
    puuid = str(profile.get("puuid") or resolve_obj.get("puuid") or "").strip()
    server_id = str(
        profile.get("serverId")
        or candidate_obj.get("serverId")
        or resolve_obj.get("recommendedServerId")
        or ""
    ).strip()
    game_name = str(profile.get("gameName") or resolve_obj.get("gameName") or "").strip()
    tag_line = str(profile.get("tagLine") or resolve_obj.get("tagLine") or "").strip()
    riot_id = str(
        profile.get("riotId")
        or resolve_obj.get("riotId")
        or (f"{game_name}#{tag_line}" if game_name and tag_line else "")
    ).strip()
    basic: Dict[str, Any] = {
        "puuid": puuid,
        "gameName": game_name,
        "tagLine": tag_line,
        "_resolved_puuid": puuid,
        "_resolved_server_id": server_id,
        "name": riot_id,
        "displayName": riot_id,
        "summonerName": riot_id,
    }
    icon = _int_value(profile.get("profileIconId"))
    if icon is None:
        icon = _int_value(candidate_obj.get("profileIconId"))
    if icon is not None:
        basic["profileIconId"] = icon
    level = _int_value(profile.get("level"))
    if level is None:
        level = _int_value(candidate_obj.get("level"))
    if level is not None:
        basic["level"] = level
    matches_obj = report_obj.get("matches") if isinstance(report_obj.get("matches"), dict) else {}
    raw_items = matches_obj.get("items") if isinstance(matches_obj.get("items"), list) else []
    match_stamps = [
        iso_timestamp_ms(item.get("playedAt"))
        for item in raw_items if isinstance(item, dict)
    ]
    latest_match_ms = max((value for value in match_stamps if value is not None), default=None)
    stamp = max(
        (
            value for value in (
                iso_timestamp_ms(profile.get("lastGameAt")),
                latest_match_ms,
            ) if value is not None
        ),
        default=None,
    )
    if stamp is not None:
        basic["lastGameDate"] = stamp
    if isinstance(profile.get("lastGameAt"), str) and profile.get("lastGameAt"):
        basic["lastGameAt"] = profile["lastGameAt"]
    if isinstance(profile.get("privacy"), str) and profile.get("privacy"):
        basic["privacy"] = profile["privacy"]

    ranked_source = report_obj.get("ranked") if isinstance(report_obj.get("ranked"), dict) else {}
    queues: list[Dict[str, Any]] = []
    for key, queue_type in (("solo", "RANKED_SOLO_5x5"), ("flex", "RANKED_FLEX_SR")):
        queue_source = ranked_source.get(key)
        if not isinstance(queue_source, dict) or not queue_source.get("tier"):
            continue
        queue: Dict[str, Any] = {
            "queueType": queue_type,
            "tier": str(queue_source.get("tier") or ""),
            "wins": _int_value(queue_source.get("wins")) or 0,
            "losses": _int_value(queue_source.get("losses")) or 0,
        }
        division = queue_source.get("division") or queue_source.get("rank")
        if division:
            queue["rank"] = str(division)
        lp = _int_value(queue_source.get("lp", queue_source.get("leaguePoints")))
        if lp is not None:
            queue["leaguePoints"] = lp
        if ranked_source.get("highestTier"):
            queue["highestTier"] = ranked_source["highestTier"]
        previous = queue_source.get("previousTier") or ranked_source.get("previousSeasonTier")
        if previous:
            queue["previousSeasonEndTier"] = previous
        queues.append(queue)

    history: list[Dict[str, Any]] = []
    seen_games: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        game_id = item.get("gameId")
        if game_id is None:
            continue
        game_key = str(game_id)
        if game_key in seen_games:
            continue
        platform = str(item.get("serverId") or server_id or "").strip()
        if not platform:
            continue
        self_obj = item.get("self") if isinstance(item.get("self"), dict) else {}
        roster = item.get("players") if isinstance(item.get("players"), list) else []
        participants: list[Dict[str, Any]] = []
        target_added = False
        for roster_player in roster:
            if not isinstance(roster_player, dict):
                continue
            is_target = bool(roster_player.get("isSelf")) or str(roster_player.get("puuid") or "").strip() == puuid
            if is_target:
                if target_added:
                    continue
                target_added = True
                participants.append(_legacy_target_participant(roster_player, self_obj, item, puuid))
            else:
                participants.append(_legacy_peer_participant(roster_player))
        if not target_added:
            if not self_obj:
                continue
            participants.append(_legacy_target_participant({}, self_obj, item, puuid))
        played_ms = iso_timestamp_ms(item.get("playedAt"))
        duration = _int_value(item.get("gameDuration")) or 0
        game: Dict[str, Any] = {
            "gameId": game_id,
            "platformId": platform,
            "gameDuration": duration,
            "queueId": _int_value(item.get("queueId")),
            "gameMode": str(item.get("gameMode") or ""),
            "participants": participants,
        }
        if played_ms is not None:
            game["gameCreation"] = played_ms
            game["gameEndTimestamp"] = played_ms + max(duration, 0) * 1000
        history.append(game)
        seen_games.add(game_key)

    basic_ok = bool(puuid and server_id and game_name and tag_line)
    return {
        LEGACY_BASIC_URL: {"success": basic_ok, "data": basic if basic_ok else None},
        LEGACY_RANKED_URL: {"success": True, "data": {"queues": queues}},
        LEGACY_HISTORY_URL: {"success": True, "data": history},
    }


class So1Client:
    transport = "playwright"

    def __init__(self, username: str, password: str, headless: bool = True, timeout_ms: int = 15000) -> None:
        self.username = username
        self.password = password
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.logger = logging.getLogger(self.__class__.__name__)
        self._state_path = os.path.join(os.path.dirname(__file__), ".so1_state.json")
        self._token_path = os.path.join(os.path.dirname(__file__), ".so1_token.txt")
        self._browser: Optional[Browser] = None
        self._pw_manager: Any = None
        self._browser_lock = asyncio.Lock()
        self._manual_login_lock = asyncio.Lock()
        raw_max_pages = os.getenv("SO1_MAX_CONCURRENT_PAGES", "2").strip()
        try:
            parsed_max_pages = int(raw_max_pages)
        except ValueError as exc:
            raise ValueError("SO1_MAX_CONCURRENT_PAGES must be an integer") from exc
        if parsed_max_pages < 1 or parsed_max_pages > 32:
            raise ValueError("SO1_MAX_CONCURRENT_PAGES must be between 1 and 32")
        self._max_concurrent_pages = parsed_max_pages
        self._query_semaphore = asyncio.Semaphore(self._max_concurrent_pages)
        self._readiness_cache: tuple[float, bool, str] = (0.0, False, "not_checked")

    async def init_browser(self):
        async with self._browser_lock:
            if self._browser is not None and self._browser.is_connected():
                return
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._pw_manager is None:
                self._pw_manager = await async_playwright().start()
            self._browser = await self._pw_manager.chromium.launch(headless=self.headless)
            self.logger.info("Chromium browser started")

    async def close_browser(self):
        async with self._browser_lock:
            if self._browser:
                await self._browser.close()
                self._browser = None
            if self._pw_manager:
                await self._pw_manager.stop()
                self._pw_manager = None
        self.logger.info("Chromium browser closed")

    async def bootstrap_manual_login(self, wait_seconds: int = 180) -> None:
        if self._manual_login_lock.locked():
            raise So1ClientError("manual login is already in progress")
        async with self._manual_login_lock:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=False)
                context: BrowserContext | None = None
                try:
                    if os.path.exists(self._state_path):
                        context = await browser.new_context(storage_state=self._state_path)
                    else:
                        context = await browser.new_context()
                    page = await context.new_page()
                    await page.goto("https://lolso1.com/login", wait_until="domcontentloaded", timeout=60000)
                    deadline = time.time() + wait_seconds
                    while time.time() < deadline:
                        await page.wait_for_timeout(1000)
                        if await self._is_logged_in(page):
                            await context.storage_state(path=self._state_path)
                            self._readiness_cache = (time.monotonic(), True, "authenticated")
                            return
                    raise So1ClientError("manual login timed out")
                finally:
                    try:
                        if context is not None:
                            await context.close()
                    finally:
                        await browser.close()

    async def _is_logged_in(self, page: Page) -> bool:
        try:
            result = await page.evaluate(
                """async () => {
                    const res = await fetch('https://r1.lolso1.com/api/users/me', {
                        method: 'GET',
                        credentials: 'include',
                        cache: 'no-store'
                    })
                    const data = await res.json().catch(() => null)
                    return !!(res.ok && data && !data.error && (data.username || data.id))
                }"""
            )
            return bool(result)
        except Exception:
            return False

    @measured("so1_auth")
    async def _login(self, page: Page) -> None:
        if await self._is_logged_in(page):
            self._readiness_cache = (time.monotonic(), True, "authenticated")
            return
        self.logger.info("so1 session is missing or expired, logging in")
        payload = await page.evaluate(
            """async ({account, password}) => {
                const res = await fetch('https://r1.lolso1.com/api/sessions', {
                    method: 'POST',
                    credentials: 'include',
                    cache: 'no-store',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({account, password, rememberMe: true})
                })
                const data = await res.json().catch(() => null)
                return {ok: res.ok, status: res.status, data}
            }""",
            {"account": self.username, "password": self.password},
        )
        payload = payload if isinstance(payload, dict) else {}
        data = payload.get("data") if isinstance(payload, dict) else None
        if not (payload.get("ok") and isinstance(data, dict) and not data.get("error")
                and (data.get("username") or data.get("id"))):
            msg = ""
            if isinstance(data, dict):
                error = data.get("error") if isinstance(data.get("error"), dict) else {}
                msg = str(error.get("code") or data.get("message") or "")
            raise So1ClientError(f"so1 login failed: {msg or payload}")
        await page.context.storage_state(path=self._state_path)
        if not await self._is_logged_in(page):
            raise So1ClientError("so1 login did not produce a valid session")
        self.logger.info("so1 login succeeded")
        self._readiness_cache = (time.monotonic(), True, "authenticated")

    async def check_readiness(self, ttl_seconds: float = 30.0) -> Dict[str, Any]:
        browser = self._browser
        if browser is None or not browser.is_connected():
            return {"browser_up": False, "session_authenticated": False, "reason": "browser_down"}
        cached_at, cached_ok, cached_reason = self._readiness_cache
        if cached_at and time.monotonic() - cached_at <= max(1.0, float(ttl_seconds)):
            return {
                "browser_up": True,
                "session_authenticated": cached_ok,
                "reason": cached_reason,
            }
        if not os.path.isfile(self._state_path):
            self._readiness_cache = (time.monotonic(), False, "session_missing")
            return {"browser_up": True, "session_authenticated": False, "reason": "session_missing"}
        context: BrowserContext | None = None
        try:
            context = await browser.new_context(storage_state=self._state_path)
            page = await context.new_page()
            await page.goto("https://lolso1.com", wait_until="domcontentloaded", timeout=min(self.timeout_ms, 10000))
            authenticated = await self._is_logged_in(page)
            reason = "authenticated" if authenticated else "session_expired_or_challenge"
        except Exception as exc:
            authenticated = False
            reason = type(exc).__name__
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
        self._readiness_cache = (time.monotonic(), authenticated, reason)
        return {"browser_up": True, "session_authenticated": authenticated, "reason": reason}

    async def _capture_debug_screenshot(self, page: Page, filename: str = "debug.png") -> None:
        try:
            logs_dir = os.path.join(os.path.dirname(__file__), "logs")
            os.makedirs(logs_dir, exist_ok=True)
            target = os.path.join(logs_dir, filename)
            await page.screenshot(path=target, full_page=True)
            self.logger.info("debug screenshot saved: %s", target)
        except Exception as exc:
            self.logger.warning("failed to save debug screenshot: %s", exc)

    async def _validate_page_state(self, page: Page) -> None:
        url = page.url or ""
        title = await page.title() or ""
        self.logger.info("so1 page state url=%s title=%s", url, title)
        if "lolso1.com" not in url:
            await self._capture_debug_screenshot(page)
            raise So1ClientError(f"unexpected page url: {url}")
        state = await page.evaluate(
            """() => {
                const text = document.body && document.body.innerText ? document.body.innerText : ''
                const hasApp = !!document.querySelector('#__next, [data-nextjs-root], main, input')
                return {textLen: text.length, hasApp, text: text.slice(0, 1000)}
            }"""
        )
        if int((state or {}).get("textLen") or 0) < 20 and not bool((state or {}).get("hasApp")):
            await self._capture_debug_screenshot(page)
            raise So1ClientError("so1 page content is abnormal")
        challenge_text = str((state or {}).get("text") or "").lower()
        if "captcha" in challenge_text or "verify" in challenge_text:
            await self._capture_debug_screenshot(page)
            raise So1ClientError("so1 page requires verification; run /cross_session_init first")

    async def _new_context(self) -> BrowserContext:
        await self.init_browser()
        try:
            if os.path.exists(self._state_path):
                return await self._browser.new_context(storage_state=self._state_path)
            return await self._browser.new_context()
        except Exception as exc:
            msg = str(exc).lower()
            if "browser has been closed" in msg or "target page, context or browser has been closed" in msg:
                self.logger.warning("browser instance is stale, rebuilding: %s", exc)
                await self.close_browser()
                await self.init_browser()
                if os.path.exists(self._state_path):
                    return await self._browser.new_context(storage_state=self._state_path)
                return await self._browser.new_context()
            raise

    @measured("so1_query")
    async def query_summoner(self, summoner_name: str, region_name: Optional[str] = None) -> Dict[str, Any]:
        async with observed_slot(self._query_semaphore):
            last_error = ""
            for attempt in range(3):
                context = None
                page = None
                try:
                    context = await self._new_context()
                    page = await context.new_page()
                    await page.goto("https://lolso1.com/", wait_until="domcontentloaded", timeout=60000)
                    await page.wait_for_selector("input", state="visible", timeout=30000)
                    await self._validate_page_state(page)
                    await self._login(page)
                    if region_name:
                        await page.evaluate("(region) => window.localStorage.setItem('default-area', region)", region_name)

                    raw = await self._query_summoner_via_signed_api(page, summoner_name, region_name)
                    await context.storage_state(path=self._state_path)
                    return raw
                except So1ClientError as exc:
                    last_error = str(exc)
                    self.logger.warning("so1 query failed attempt=%s error=%s", attempt + 1, type(exc).__name__)
                    if page is not None:
                        await self._capture_debug_screenshot(page)
                except Exception as exc:
                    last_error = str(exc)
                    self.logger.warning("so1 query exception attempt=%s error=%s", attempt + 1, type(exc).__name__)
                    if page is not None:
                        await self._capture_debug_screenshot(page)
                    msg = str(exc).lower()
                    if "browser has been closed" in msg or "target page, context or browser has been closed" in msg:
                        await self.close_browser()
                finally:
                    if context is not None:
                        try:
                            await context.close()
                        except Exception:
                            pass
            raise So1ClientError(f"so1 query failed after retries: {last_error or 'unknown error'}")

    @measured("upstream")
    async def _query_summoner_via_signed_api(
        self, page: Page, summoner_name: str, region_name: Optional[str] = None
    ) -> Dict[str, Any]:
        game_name, tag_line = self._split_riot_id(summoner_name)
        if not game_name or not tag_line:
            raise So1ClientError("so1 api requires Riot ID format: name#tag")

        payload = await page.evaluate(
            """async ({gameName, tagLine, region}) => {
                const API = 'https://r1.lolso1.com'
                const post = async (path, body) => {
                    const response = await fetch(`${API}${path}`, {
                        method: 'POST',
                        credentials: 'include',
                        cache: 'no-store',
                        headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                        body: JSON.stringify(body)
                    })
                    const text = await response.text()
                    let data = null
                    try { data = text ? JSON.parse(text) : null } catch { data = {message: text} }
                    return {ok: response.ok, status: response.status, data}
                }
                const resolve = await post('/api/league/players/resolve', {gameName, tagLine})
                if (!resolve.ok || !resolve.data || !resolve.data.puuid) {
                    return {ok: false, stage: 'resolve', resolve: resolve.data, status: resolve.status}
                }
                const candidates = Array.isArray(resolve.data.candidates) ? resolve.data.candidates : []
                const wanted = String(region || '').trim().toLowerCase()
                let candidate = null
                if (wanted) {
                    candidate = candidates.find((item) =>
                        String(item.serverId || '').toLowerCase() === wanted
                        || String(item.serverName || '').toLowerCase() === wanted
                    ) || null
                }
                if (!candidate) {
                    candidate = candidates.find((item) =>
                        String(item.serverId || '') === String(resolve.data.recommendedServerId || '')
                    ) || candidates[0] || null
                }
                const serverId = candidate && candidate.serverId
                const puuid = resolve.data.puuid
                if (!serverId) {
                    return {ok: false, stage: 'resolve', resolve: resolve.data, status: resolve.status}
                }
                const report = await post('/api/league/players/report', {
                    serverId, puuid, gameMode: 'all', page: 1, pageSize: 20,
                    timezone: 'Asia/Shanghai', forceRefresh: false
                })
                if (!report.ok || !report.data || !report.data.report) {
                    return {ok: false, stage: 'report', report: report.data, status: report.status}
                }
                return {ok: true, resolve: resolve.data, candidate, report: report.data}
            }""",
            {"gameName": game_name, "tagLine": tag_line, "region": str(region_name or "")},
        )
        if not isinstance(payload, dict) or not payload.get("ok"):
            stage = payload.get("stage") if isinstance(payload, dict) else "unknown"
            raise So1ClientError(f"so1 api query failed at {stage}")
        report_response = payload.get("report") if isinstance(payload.get("report"), dict) else {}
        raw = build_legacy_payload_from_report(
            report_response.get("report"), payload.get("resolve"), payload.get("candidate")
        )
        if not raw[LEGACY_BASIC_URL].get("success"):
            raise So1ClientError("so1 player lookup failed")
        return raw

    def _split_riot_id(self, summoner_name: str) -> tuple[str, str]:
        if "#" not in summoner_name:
            return summoner_name.strip(), ""
        game_name, tag_line = summoner_name.split("#", 1)
        return game_name.strip(), tag_line.strip()

    @measured("parse")
    async def _parse_and_store_response(self, response, responses_dict):
        try:
            resp_json = await response.json()
            if "/server_info" in response.url:
                responses_dict["server_info"] = self._unwrap_new_response(resp_json)
            elif "/overview" in response.url:
                responses_dict["overview"] = self._unwrap_new_response(resp_json)
            elif "/match_analysis" in response.url:
                responses_dict["match_analysis"] = self._unwrap_new_response(resp_json)
            self.logger.debug("intercepted %s", response.url)
        except Exception as exc:
            self.logger.debug("failed to parse response from %s: %s", response.url, exc)

    def _unwrap_new_response(self, payload: Any) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            return {"success": False, "error": {"message": "invalid response"}}
        err_code = payload.get("errCode", payload.get("code"))
        if err_code in (None, "0000", "0", 0):
            return {"success": True, "data": payload.get("data", payload)}
        return {
            "success": False,
            "error": {
                "errCode": err_code,
                "message": payload.get("message") or "request failed",
                "requestID": payload.get("requestID"),
            },
        }

    def _build_legacy_payload(self, responses: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        overview = responses.get("overview") or {}
        match_analysis = responses.get("match_analysis") or {}
        overview_data = overview.get("data") if overview.get("success") else {}
        match_data = match_analysis.get("data") if match_analysis.get("success") else {}
        overview_data = overview_data if isinstance(overview_data, dict) else {}
        match_data = match_data if isinstance(match_data, dict) else {}

        base = overview_data.get("base") if isinstance(overview_data.get("base"), dict) else {}
        ranked = overview_data.get("ranked") if isinstance(overview_data.get("ranked"), dict) else {}
        queues = ranked.get("queues") if isinstance(ranked.get("queues"), dict) else ranked.get("queues")
        if isinstance(queues, dict):
            queues = list(queues.values())
        elif not isinstance(queues, list):
            queues = []

        basic_data = dict(base)
        # Keep independent server-resolution evidence for the service gate.
        server = responses.get("server_info") or {}
        server_data = server.get("data") if server.get("success") else None
        if isinstance(server_data, dict):
            basic_data["_resolved_puuid"] = server_data.get("puuid")
            basic_data["_resolved_server_id"] = server_data.get("serverId")
        if base:
            game_name = str(base.get("gameName") or base.get("name") or "").strip()
            tag_line = str(base.get("tagLine") or base.get("riotIdTagline") or "").strip()
            display_name = f"{game_name}#{tag_line}" if game_name and tag_line else game_name
            basic_data.setdefault("name", display_name)
            basic_data.setdefault("displayName", display_name)
            basic_data.setdefault("summonerName", display_name)
            basic_data.setdefault("profileIconId", base.get("profileIconId"))
            basic_data.setdefault("level", base.get("level"))

        history = match_data.get("matchHistory")
        if not isinstance(history, list):
            history = []

        basic_payload = {"success": bool(base), "data": basic_data if base else None}
        ranked_payload = {"success": True, "data": {"queues": queues}}
        history_payload = {"success": bool(match_analysis.get("success")), "data": history}

        if not basic_payload["success"]:
            basic_payload["error"] = self._legacy_error(responses.get("server_info"), responses.get("overview"))
        if not history_payload["success"]:
            history_payload["error"] = self._legacy_error(responses.get("match_analysis"))

        return {
            LEGACY_BASIC_URL: basic_payload,
            LEGACY_RANKED_URL: ranked_payload,
            LEGACY_HISTORY_URL: history_payload,
        }

    def _legacy_error(self, *payloads: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            if payload.get("success") is False and isinstance(payload.get("error"), dict):
                return payload["error"]
        return {"message": "no valid so1 response"}

    def _extract_response_error(self, payload: Dict[str, Any]) -> str:
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            return str(error.get("message") or error.get("errCode") or "")
        return ""
