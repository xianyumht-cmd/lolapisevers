import logging
import hashlib
import json
import re
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import pymysql
from pymysql.cursors import DictCursor

from services.storage_governance import (
    MIB, SNAPSHOT_DELETE_BATCH, SNAPSHOT_MAX_BYTES, SNAPSHOT_MAX_ROWS,
    SNAPSHOT_RETENTION_DAYS, disk_state, optional_writes_allowed,
)


class Database:
    _DATABASE_RE = re.compile(r"[A-Za-z0-9_]{1,64}\Z")
    _ALLOWED_CHARSETS = frozenset({"utf8mb4", "utf8", "latin1", "ascii"})
    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        database: str,
        charset: str = "utf8mb4",
    ) -> None:
        """初始化数据库连接配置并自动建库建表。"""
        self.logger = logging.getLogger(self.__class__.__name__)
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        normalized_database = str(database or "").strip()
        normalized_charset = str(charset or "").strip().lower()
        if not self._DATABASE_RE.fullmatch(normalized_database):
            raise ValueError("MYSQL_DATABASE 只能包含字母、数字和下划线，长度为 1-64")
        if normalized_charset not in self._ALLOWED_CHARSETS:
            raise ValueError("MySQL charset 不在允许列表中")
        self.database = normalized_database
        self.charset = normalized_charset
        self._snapshot_datadir = None
        self._ensure_database_and_tables()

    @contextmanager
    def _connection(self, with_db: bool = True, *, timeout: Optional[int] = None):
        """提供数据库连接上下文。"""
        conn = pymysql.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            database=self.database if with_db else None,
            charset=self.charset,
            autocommit=True,
            cursorclass=DictCursor,
            **({"connect_timeout": timeout, "read_timeout": timeout, "write_timeout": timeout}
               if timeout is not None else {}),
        )
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_database_and_tables(self) -> None:
        """创建数据库与业务表结构。"""
        with self._connection(with_db=False) as conn:
            with conn.cursor() as cur:
                cur.execute(f"CREATE DATABASE IF NOT EXISTS `{self.database}` DEFAULT CHARACTER SET {self.charset}")
        with self._connection(with_db=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS summoners (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        name VARCHAR(64) NOT NULL,
                        puuid VARCHAR(128) NOT NULL UNIQUE,
                        last_update DATETIME NOT NULL,
                        INDEX idx_summoner_name (name),
                        INDEX idx_summoner_last_update (last_update)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS matches (
                        match_id BIGINT PRIMARY KEY,
                        game_time DATETIME NOT NULL,
                        duration INT NOT NULL,
                        INDEX idx_match_game_time (game_time)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS match_participants (
                        id BIGINT AUTO_INCREMENT PRIMARY KEY,
                        match_id BIGINT NOT NULL,
                        puuid VARCHAR(128) NOT NULL DEFAULT '',
                        name VARCHAR(64) NOT NULL,
                        champion VARCHAR(64) NOT NULL,
                        kills INT NOT NULL DEFAULT 0,
                        deaths INT NOT NULL DEFAULT 0,
                        assists INT NOT NULL DEFAULT 0,
                        win TINYINT(1) NOT NULL DEFAULT 0,
                        damage INT NULL,
                        gold INT NULL,
                        UNIQUE KEY uq_match_player (match_id, puuid, name),
                        INDEX idx_participant_name (name),
                        INDEX idx_participant_puuid (puuid),
                        INDEX idx_participant_match (match_id),
                        CONSTRAINT fk_match_id FOREIGN KEY (match_id) REFERENCES matches(match_id) ON DELETE CASCADE
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cross_query_snapshots (
                        id BIGINT AUTO_INCREMENT PRIMARY KEY,
                        query_name VARCHAR(128) NOT NULL,
                        region VARCHAR(32) NOT NULL,
                        display_name VARCHAR(128) NULL,
                        payload_pretty LONGTEXT NOT NULL,
                        payload_raw LONGTEXT NULL,
                        is_success TINYINT(1) NOT NULL DEFAULT 0,
                        updated_at DATETIME NOT NULL,
                        UNIQUE KEY uq_cross_snapshot (query_name, region),
                        INDEX idx_cross_updated_at (updated_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
        self.logger.info("数据库与表初始化完成")

    def ping(self) -> bool:
        """Verify that the configured database can execute a trivial query."""
        with self._connection(with_db=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                return cur.fetchone() is not None

    def upsert_summoner(self, name: str, puuid: str, last_update: Optional[datetime] = None) -> None:
        """插入或更新召唤师记录。"""
        ts = last_update or datetime.now()
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO summoners (name, puuid, last_update)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        name = VALUES(name),
                        last_update = VALUES(last_update)
                    """,
                    (name, puuid, ts),
                )

    def touch_summoner(self, puuid: str) -> None:
        """刷新召唤师更新时间。"""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE summoners SET last_update=%s WHERE puuid=%s", (datetime.now(), puuid))

    def get_summoner_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        """按名字查询最近更新的召唤师记录。"""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, name, puuid, last_update FROM summoners WHERE name=%s ORDER BY last_update DESC LIMIT 1",
                    (name,),
                )
                return cur.fetchone()

    def upsert_match(self, match_id: int, game_time: datetime, duration: int) -> None:
        """插入或更新比赛元信息。"""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO matches (match_id, game_time, duration)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        game_time = VALUES(game_time),
                        duration = VALUES(duration)
                    """,
                    (match_id, game_time, duration),
                )

    def upsert_match_participants(self, rows: Iterable[Dict[str, Any]]) -> None:
        """批量插入或更新比赛参与者信息。"""
        values = [
            (
                int(row["match_id"]),
                row.get("puuid") or "",
                row.get("name") or "",
                row.get("champion") or "",
                int(row.get("kills", 0)),
                int(row.get("deaths", 0)),
                int(row.get("assists", 0)),
                1 if row.get("win") else 0,
                row.get("damage"),
                row.get("gold"),
            )
            for row in rows
        ]
        if not values:
            return
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO match_participants
                    (match_id, puuid, name, champion, kills, deaths, assists, win, damage, gold)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        champion = VALUES(champion),
                        kills = VALUES(kills),
                        deaths = VALUES(deaths),
                        assists = VALUES(assists),
                        win = VALUES(win),
                        damage = VALUES(damage),
                        gold = VALUES(gold)
                    """,
                    values,
                )

    def get_recent_matches_for_player(self, *, name: Optional[str] = None, puuid: Optional[str] = None, limit: int = 10) -> List[Dict[str, Any]]:
        """按name或puuid读取最近比赛。"""
        if not name and not puuid:
            return []
        where = []
        params: List[Any] = []
        if puuid:
            where.append("mp.puuid = %s")
            params.append(puuid)
        if name:
            where.append("mp.name = %s")
            params.append(name)
        where_sql = " OR ".join(where)
        params.append(limit)
        sql = f"""
            SELECT
                mp.match_id,
                m.game_time,
                m.duration,
                mp.name,
                mp.puuid,
                mp.champion,
                mp.kills,
                mp.deaths,
                mp.assists,
                mp.win,
                mp.damage,
                mp.gold
            FROM match_participants mp
            JOIN matches m ON m.match_id = mp.match_id
            WHERE {where_sql}
            ORDER BY m.game_time DESC
            LIMIT %s
        """
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return cur.fetchall() or []

    def get_hidden_query_data(self, name: str, limit: int = 10) -> Dict[str, Any]:
        """读取隐藏战绩分析所需的统计数据。"""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM match_participants WHERE name=%s", (name,))
                found_matches = int((cur.fetchone() or {}).get("cnt", 0))
                cur.execute(
                    """
                    SELECT champion, COUNT(*) AS use_count
                    FROM match_participants
                    WHERE name=%s
                    GROUP BY champion
                    ORDER BY use_count DESC, champion ASC
                    LIMIT 5
                    """,
                    (name,),
                )
                heroes = cur.fetchall() or []
                cur.execute(
                    """
                    SELECT AVG((kills + assists) / GREATEST(deaths, 1)) AS avg_kda
                    FROM match_participants
                    WHERE name=%s
                    """,
                    (name,),
                )
                avg_kda = float((cur.fetchone() or {}).get("avg_kda") or 0.0)
                cur.execute(
                    """
                    SELECT
                        mp.match_id,
                        m.game_time,
                        mp.champion,
                        mp.kills,
                        mp.deaths,
                        mp.assists,
                        mp.win
                    FROM match_participants mp
                    JOIN matches m ON m.match_id = mp.match_id
                    WHERE mp.name=%s
                    ORDER BY m.game_time DESC
                    LIMIT %s
                    """,
                    (name, limit),
                )
                recent = cur.fetchall() or []
                return {
                    "found_matches": found_matches,
                    "recent_heroes": heroes,
                    "kda_estimate": avg_kda,
                    "recent_matches": recent,
                }

    def upsert_cross_snapshot(
        self,
        *,
        query_name: str,
        region: str,
        display_name: str,
        payload_pretty: Dict[str, Any],
        payload_raw: Optional[Dict[str, Any]],
        is_success: bool,
        updated_at: Optional[datetime] = None,
    ) -> None:
        """写入或更新跨区查询快照。"""
        ts = updated_at or datetime.now()
        pretty_text = json.dumps(payload_pretty, ensure_ascii=False)
        raw_text = json.dumps(payload_raw, ensure_ascii=False) if payload_raw is not None else None
        if (len(pretty_text.encode("utf-8")) + len((raw_text or "").encode("utf-8"))
                > SNAPSHOT_MAX_BYTES or not optional_writes_allowed()):
            return
        with self._connection(timeout=3) as conn:
            with conn.cursor() as cur:
                if not self._snapshot_lock(cur):
                    return
                volume = self._snapshot_volume(cur)
                if volume["state"] not in {"ok", "remote"}:
                    return
                if self._snapshot_row_count(cur) >= SNAPSHOT_MAX_ROWS:
                    return
                cur.execute(
                    """
                    INSERT INTO cross_query_snapshots
                    (query_name, region, display_name, payload_pretty, payload_raw, is_success, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        display_name = IF(VALUES(updated_at) >= updated_at, VALUES(display_name), display_name),
                        payload_pretty = IF(VALUES(updated_at) >= updated_at, VALUES(payload_pretty), payload_pretty),
                        payload_raw = IF(VALUES(updated_at) >= updated_at, VALUES(payload_raw), payload_raw),
                        is_success = IF(VALUES(updated_at) >= updated_at, VALUES(is_success), is_success),
                        updated_at = GREATEST(updated_at, VALUES(updated_at))
                    """,
                    (query_name, region, display_name, pretty_text, raw_text, 1 if is_success else 0, ts),
                )

    def _snapshot_lock(self, cur) -> bool:
        # Server-scoped lock serializes quota admission and reaping across processes.
        # This connection owns it; closing the connection releases it.
        lock_name = "lapi-snapshot-" + hashlib.sha256(self.database.encode()).hexdigest()[:40]
        cur.execute("SELECT GET_LOCK(%s, 0) AS acquired", (lock_name,))
        return bool((cur.fetchone() or {}).get("acquired"))

    def _snapshot_volume(self, cur) -> dict:
        # Never interpret a remote server's data directory as a local path.
        if self.host.lower() not in {"127.0.0.1", "localhost", "::1"}:
            return {"state": "remote", "free": None, "total": None}
        if self._snapshot_datadir is None:
            cur.execute("SELECT @@datadir AS datadir")
            value = (cur.fetchone() or {}).get("datadir")
            if value:
                path = Path(value)
                if path.is_absolute() and path.is_dir():
                    self._snapshot_datadir = path
        if self._snapshot_datadir is None:
            return {"state": "unknown", "free": None, "total": None}
        return disk_state(self._snapshot_datadir)

    @staticmethod
    def _snapshot_row_count(cur) -> int:
        cur.execute(
            "SELECT COUNT(*) AS n FROM (SELECT id FROM cross_query_snapshots LIMIT %s) AS bounded",
            (SNAPSHOT_MAX_ROWS + 1,),
        )
        return int(cur.fetchone()["n"])

    def reap_cross_snapshots(self) -> dict:
        """Delete only this regenerable cache, at most two small autocommit batches."""
        with self._connection(timeout=3) as conn:
            with conn.cursor() as cur:
                if not self._snapshot_lock(cur):
                    return {"state": "busy", "deleted": 0}
                volume = self._snapshot_volume(cur)
                if volume["state"] in {"critical", "unknown", "remote"}:
                    return {"state": "deferred_disk", "deleted": 0, "volume": volume}
                cur.execute("SET SESSION innodb_lock_wait_timeout=2")
                cutoff = datetime.now() - timedelta(days=SNAPSHOT_RETENTION_DAYS)
                deleted, expired_backlog, oversized = self._delete_snapshot_batch(cur, cutoff)
                count = self._snapshot_row_count(cur)
                if count >= SNAPSHOT_MAX_ROWS and volume["state"] == "ok":
                    more, _, extra_oversized = self._delete_snapshot_batch(cur)
                    deleted += more
                    oversized += extra_oversized
                    count = self._snapshot_row_count(cur)
                return {"state": "ok", "deleted": deleted, "bounded_row_count": count,
                        "row_count_capped": count > SNAPSHOT_MAX_ROWS, "volume": volume,
                        "oversized_legacy_rows_seen": oversized,
                        "backlog": expired_backlog or count >= SNAPSHOT_MAX_ROWS}

    @staticmethod
    def _delete_snapshot_batch(cur, cutoff=None) -> tuple[int, bool, int]:
        # Legacy rows can exceed the new payload cap; limit estimated binlog amplification.
        where = " WHERE updated_at < %s" if cutoff is not None else ""
        args = (cutoff, SNAPSHOT_DELETE_BATCH) if cutoff is not None else (SNAPSHOT_DELETE_BATCH,)
        cur.execute(
            "SELECT id, OCTET_LENGTH(payload_pretty)+COALESCE(OCTET_LENGTH(payload_raw),0) AS payload_bytes "
            "FROM cross_query_snapshots" + where + " ORDER BY updated_at,id LIMIT %s", args,
        )
        rows = cur.fetchall()
        ids = []
        total = oversized = 0
        budget = 16 * MIB
        for row in rows:
            size = int(row["payload_bytes"])
            if size > budget:
                oversized += 1
                continue
            if total + size > budget:
                break
            ids.append(int(row["id"]))
            total += size
        if not ids:
            return 0, False, oversized
        placeholders = ",".join(["%s"] * len(ids))
        guard = " AND updated_at < %s" if cutoff is not None else ""
        params = (*ids, cutoff) if cutoff is not None else tuple(ids)
        cur.execute("DELETE FROM cross_query_snapshots WHERE id IN (" + placeholders + ")" + guard, params)
        deleted = cur.rowcount
        return deleted, len(rows) >= SNAPSHOT_DELETE_BATCH or deleted < len(rows) - oversized, oversized

    def snapshot_storage_status(self) -> dict:
        """Metadata only. TABLE_ROWS and allocated bytes are estimates in InnoDB."""
        with self._connection(timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT TABLE_ROWS AS estimated_rows, DATA_LENGTH AS data_bytes, "
                    "INDEX_LENGTH AS index_bytes, DATA_FREE AS free_bytes "
                    "FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s "
                    "AND TABLE_NAME='cross_query_snapshots'", (self.database,),
                )
                result = cur.fetchone() or {}
                result["volume"] = self._snapshot_volume(cur)
                cur.execute("SELECT @@datadir AS datadir")
                result["data_directory"] = (cur.fetchone() or {}).get("datadir")
                result["database"] = self.database
                return result

    def binlog_storage_status(self) -> dict:
        """Read-only diagnostics; missing privileges must remain unknown."""
        result = {}
        with self._connection(timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute("SHOW VARIABLES WHERE Variable_name IN "
                            "('version','log_bin','binlog_expire_logs_seconds','expire_logs_days','log_bin_basename')")
                result["variables"] = {row["Variable_name"]: row["Value"] for row in cur.fetchall()}
                try:
                    cur.execute("SHOW BINARY LOGS")
                    rows = cur.fetchall()
                    result.update(bytes=sum(int(row["File_size"]) for row in rows), files=len(rows))
                except pymysql.MySQLError:
                    result.update(bytes=None, files=None)
        return result

    def get_cross_snapshot(self, *, query_name: str, region: str) -> Optional[Dict[str, Any]]:
        """读取跨区查询最近快照。"""
        with self._connection(timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT query_name, region, display_name, payload_pretty, payload_raw, is_success, updated_at
                    FROM cross_query_snapshots
                    WHERE query_name=%s AND region=%s
                    LIMIT 1
                    """,
                    (query_name, region),
                )
                row = cur.fetchone()
                if not row:
                    return None
                pretty = row.get("payload_pretty")
                raw = row.get("payload_raw")
                try:
                    row["payload_pretty"] = json.loads(pretty) if isinstance(pretty, str) else None
                except Exception:
                    row["payload_pretty"] = None
                try:
                    row["payload_raw"] = json.loads(raw) if isinstance(raw, str) else None
                except Exception:
                    row["payload_raw"] = None
                return row
