from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
import zipfile
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from db import Database
from services import service_quality as quality
from services import storage_governance as storage
from services.cross_snapshot_service import get_cross_snapshot, upsert_cross_snapshot
from services.image_asset_store import DiskImageAssetStore
from lanzou_update_push_api_server import log_facade, release_updater


class StorageGovernanceTests(unittest.TestCase):
    def test_snapshot_age_boundary_unknown_and_future(self):
        now = datetime(2026, 12, 2, 8)
        self.assertTrue(storage.snapshot_is_current(now - timedelta(days=7), now))
        self.assertFalse(storage.snapshot_is_current(now - timedelta(days=7, seconds=1), now))
        self.assertFalse(storage.snapshot_is_current(now + timedelta(seconds=1), now))
        self.assertFalse(storage.snapshot_is_current(None, now))
        self.assertFalse(storage.snapshot_is_current("bad", now))

    def test_persistence_failure_does_not_raise_and_old_fallback_rejected(self):
        db = Mock()
        db.upsert_cross_snapshot.side_effect = OSError("disk full")
        asyncio.run(upsert_cross_snapshot(db, query_name="a", region="AUTO",
                                          display_name="a", payload_pretty={}, payload_raw={}))
        db.get_cross_snapshot.return_value = {"updated_at": datetime.now() - timedelta(days=8)}
        self.assertIsNone(asyncio.run(get_cross_snapshot(db, query_name="a", region="AUTO")))
        db.get_cross_snapshot.return_value = {"updated_at": datetime.now() - timedelta(seconds=1)}
        self.assertIsNotNone(asyncio.run(get_cross_snapshot(db, query_name="a", region="AUTO")))
        db.get_cross_snapshot.side_effect = OSError("db unavailable")
        self.assertIsNone(asyncio.run(get_cross_snapshot(db, query_name="a", region="AUTO")))

    def database_cursor(self):
        with patch.object(Database, "_ensure_database_and_tables"):
            db = Database("localhost", 3306, "root", "", "lol_data")
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        return db, conn, cur

    def test_snapshot_write_quota_admission_and_lock(self):
        db, conn, cur = self.database_cursor()
        with patch.object(db, "_connection", return_value=nullcontext(conn)), \
             patch.object(db, "_snapshot_volume", return_value={"state": "ok"}), \
             patch("db.optional_writes_allowed", return_value=True):
            cur.fetchone.side_effect = [{"acquired": 1}, {"n": storage.SNAPSHOT_MAX_ROWS}]
            db.upsert_cross_snapshot(query_name="a", region="AUTO", display_name="a",
                                     payload_pretty={}, payload_raw={}, is_success=True)
            self.assertFalse(any("INSERT INTO" in call.args[0] for call in cur.execute.call_args_list))
            cur.reset_mock()
            cur.fetchone.side_effect = [{"acquired": 0}]
            db.upsert_cross_snapshot(query_name="a", region="AUTO", display_name="a",
                                     payload_pretty={}, payload_raw={}, is_success=True)
            self.assertEqual(cur.execute.call_count, 1)
            cur.reset_mock()
            cur.fetchone.side_effect = [{"acquired": 1}, {"n": storage.SNAPSHOT_MAX_ROWS - 1}]
            db.upsert_cross_snapshot(query_name="a", region="AUTO", display_name="a",
                                     payload_pretty={}, payload_raw={}, is_success=True)
            self.assertTrue(any("INSERT INTO cross_query_snapshots" in call.args[0]
                                for call in cur.execute.call_args_list))

    def test_snapshot_reaper_is_bounded_and_respects_critical_volume(self):
        db, conn, cur = self.database_cursor()
        cur.fetchone.side_effect = [{"acquired": 1}, {"n": storage.SNAPSHOT_MAX_ROWS + 1}, {"n": 1800}]
        cur.fetchall.side_effect = [
            [{"id": i, "payload_bytes": 1} for i in range(1, 501)],
            [{"id": i, "payload_bytes": 1} for i in range(501, 1001)],
        ]
        cur.rowcount = storage.SNAPSHOT_DELETE_BATCH
        with patch.object(db, "_connection", return_value=nullcontext(conn)), \
             patch.object(db, "_snapshot_volume", return_value={"state": "ok"}):
            result = db.reap_cross_snapshots()
        deletes = [call for call in cur.execute.call_args_list if "DELETE FROM" in call.args[0]]
        self.assertEqual(len(deletes), 2)
        self.assertTrue(all("WHERE id IN (" in call.args[0] for call in deletes))
        self.assertTrue(all(len(call.args[1]) <= 501 for call in deletes))
        self.assertEqual(result["deleted"], 2 * storage.SNAPSHOT_DELETE_BATCH)
        cur.reset_mock()
        cur.fetchone.side_effect = [{"acquired": 1}]
        with patch.object(db, "_connection", return_value=nullcontext(conn)), \
             patch.object(db, "_snapshot_volume", return_value={"state": "critical"}):
            self.assertEqual(db.reap_cross_snapshots()["state"], "deferred_disk")
        self.assertFalse(any("DELETE FROM" in call.args[0] for call in cur.execute.call_args_list))

    def test_legacy_snapshot_batch_excludes_oversized_rows(self):
        cur = Mock()
        cur.fetchall.return_value = [{"id": 1, "payload_bytes": 17 * storage.MIB},
                                     {"id": 2, "payload_bytes": 10 * storage.MIB},
                                     {"id": 3, "payload_bytes": 10 * storage.MIB}]
        cur.rowcount = 1
        deleted, backlog, oversized = Database._delete_snapshot_batch(cur)
        self.assertEqual((deleted, backlog, oversized), (1, True, 1))
        self.assertEqual(cur.execute.call_args.args[1], (2,))

    def test_disk_reserve_and_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(storage.shutil, "disk_usage",
                              return_value=Mock(total=100 * storage.GIB, used=95 * storage.GIB, free=5 * storage.GIB)):
                self.assertTrue(storage.enough_update_space(Path(directory), 0))
                self.assertFalse(storage.enough_update_space(Path(directory), 1))
            with patch.object(storage.shutil, "disk_usage", side_effect=OSError("unavailable")):
                self.assertEqual(storage.disk_state(Path(directory))["state"], "unknown")
                self.assertFalse(storage.optional_writes_allowed(Path(directory)))

    def test_directory_scan_is_bounded_and_status_never_creates_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first").write_bytes(b"123")
            (root / "second").write_bytes(b"456")
            self.assertEqual(storage.directory_usage(root)["bytes"], 6)
            self.assertFalse(storage.directory_usage(root, limit=1)["complete"])
            missing = root / "absent.json"
            self.assertEqual(storage.read_status(missing)["state"], "unavailable")
            self.assertFalse(missing.exists())
            storage._write_status(missing, {"timestamp": int(time.time()) - 901})
            self.assertEqual(storage.read_status(missing)["state"], "stale")

    def test_obsolete_parts_only_and_quarantine_preserves_current_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / ("release-1-" + "a" * 12)
            current = root / ("release-2-" + "b" * 12)
            old.mkdir()
            current.mkdir()
            def part(folder, prefix):
                path = folder / ("LOLDataSystem-full-bug-repair-safe-deploy-" + prefix + "-py311-py314-winps51-v3.zip.part")
                path.write_bytes(b"data")
                os.utime(path, (1, 1))
                return path
            stale = part(old, "a" * 12)
            active = part(current, "b" * 12)
            verified = stale.with_suffix("")
            verified.write_bytes(b"verified")
            self.assertEqual(storage.reap_obsolete_parts(root, current, now=20 * 86400)["files"], 1)
            self.assertFalse(stale.exists())
            self.assertTrue(active.exists())
            self.assertTrue(verified.exists())
            live = root / "source.json"
            bad = root / "source.bad.20260101T010203000000Z.json"
            other = root / "unknown.bad.json"
            for path in (live, bad, other):
                path.write_bytes(b"content")
                os.utime(path, (1, 1))
            self.assertEqual(storage.reap_snapshot_quarantine(root, now=20 * 86400)["files"], 1)
            self.assertTrue(live.exists())
            self.assertTrue(other.exists())
            self.assertFalse(bad.exists())

    def test_image_reaper_only_owned_asset_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "champion").mkdir()
            known = root / "champion" / "1.png"
            unknown = root / "champion" / "do-not-touch.png"
            for path in (known, unknown):
                path.write_bytes(b"data")
                os.utime(path, (1, 1))
            store = DiskImageAssetStore(root, ttl_days=1)
            result = store.reap()
            self.assertEqual(result["files"], 1)
            self.assertFalse(known.exists())
            self.assertTrue(unknown.exists())

    def test_quality_prune_is_bounded_and_wal_pressure_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quality.db"
            writer = quality.QualityWriter(path)
            db = writer._connect()
            try:
                now = int(time.time())
                db.executemany("INSERT INTO quality_events VALUES (?,?,?)",
                               [(str(i), now - 8 * 86400, "{}") for i in range(1001)])
                db.execute("INSERT INTO quality_events VALUES (?,?,?)", ("fresh", now, "{}"))
                db.execute("INSERT INTO quality_buckets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (60, now - 31 * 86400, "old", "battle", "request", "", "success", 0, 1, 1, 1))
                db.commit()
                self.assertTrue(writer._prune(db, now))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM quality_events").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM quality_buckets").fetchone()[0], 0)
                self.assertFalse(writer._prune(db, now))
            finally:
                db.close()
            wal = Path(str(path) + "-wal")
            with wal.open("wb") as handle:
                handle.truncate(64 * storage.MIB)
            fake = Mock()
            self.assertFalse(writer._wal_ready(fake))
            fake.execute.assert_called_once_with("PRAGMA wal_checkpoint(TRUNCATE)")

    def test_quality_critical_volume_does_not_create_db(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quality.db"
            writer = quality.QualityWriter(path)
            writer.submit(quality.Trace("battle", "unknown").finish(200, True, 0, 1))
            with patch.object(quality, "disk_state", return_value={"state": "critical"}):
                writer.start()
                deadline = time.monotonic() + 3
                while not writer.dropped and time.monotonic() < deadline:
                    time.sleep(.02)
                writer.stop()
            self.assertFalse(path.exists())
            self.assertGreaterEqual(writer.dropped, 1)

    def test_update_space_failure_preserves_existing_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "package.zip"
            dest = root / "extracted"
            dest.mkdir()
            marker = dest / "existing"
            marker.touch()
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("new", "content")
            with patch.object(storage, "enough_update_space", return_value=False):
                with self.assertRaises(release_updater.ReleaseUpdateError):
                    release_updater._safe_extract(archive, dest)
            self.assertTrue(marker.exists())

    def test_log_reader_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.log"
            path.write_bytes(b"early-error\n" + b"x" * (2 * storage.MIB) + b"\nlatest-error\n")
            with patch.object(log_facade, "log_files", return_value={"test": path}):
                result = log_facade.read_log("test", search="error")
            self.assertTrue(result["truncated"])
            self.assertEqual(result["content"], "latest-error")

    def test_storage_page_shell_and_authenticated_api(self):
        from fastapi.testclient import TestClient
        from lanzou_update_push_api_server.config import AppConfig
        from lanzou_update_push_api_server.server import create_app
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"WEBUI_ADMIN_TOKEN": "storage-test"}):
            app = create_app(AppConfig(state_path=Path(directory) / "state.json", watchers=[], scan_on_start=False))
            with patch("lanzou_update_push_api_server.control_extensions.read_storage_status",
                       return_value={"state": "unavailable"}) as reader:
                client = TestClient(app)
                self.assertIn("storageRows", client.get("/storage-governance").text)
                self.assertEqual(client.get("/admin/storage-governance").status_code, 401)
                reader.assert_not_called()
                response = client.get("/admin/storage-governance", headers={"x-admin-token": "storage-test"})
                self.assertEqual(response.json(), {"state": "unavailable"})
