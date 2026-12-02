from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import storage_paths as paths
from lanzou_update_push_api_server import release_task_scheduler as scheduler
from lanzou_update_push_api_server import release_updater as updater
from services import storage_governance as governance


class StoragePathTests(unittest.TestCase):
    target = "a" * 40
    package = "LOLDataSystem-full-bug-repair-safe-deploy-aaaaaaaaaaaa-py311-py314-winps51-v3.zip"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        env = patch.dict(os.environ, {"PROGRAMDATA": str(self.root / "ProgramData")}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        for key, value in (("PROJECT_ROOT", self.project), ("LOCAL_DATA", self.project / "data"),
                           ("LOGS", self.project / "logs")):
            patcher = patch.object(paths, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_default_new_artifacts_are_outside_restored_checkout(self):
        self.assertEqual(paths.data_home(), self.root / "project-data")
        self.assertEqual(paths.update_home(), paths.data_home() / "updates")
        self.assertEqual(paths.update_control_home(), self.root / "ProgramData" / "LOLDataSystem" / "updates")
        self.assertEqual(paths.deployment_roots(), (paths.data_home() / "backups", paths.data_home() / "candidates"))
        self.assertEqual(paths.asset_paths()["service_quality"], self.project / "data" / "service-quality.db")
        self.assertEqual(paths.asset_paths()["contact_risk"], self.project / "data" / "contact_risk.db")
        self.assertFalse(paths.data_home().exists())
        self.assertIn("legacy_deployment_backups", paths.asset_paths())

    def test_explicit_old_update_home_retains_control_contract(self):
        custom = self.root / "custom"
        with patch.dict(os.environ, {"LOLAPI_UPDATE_HOME": str(custom), "LOLAPI_DATA_HOME": str(self.root / "data-home")}):
            self.assertEqual(paths.update_home(), custom)
            self.assertEqual(paths.update_control_home(), custom)
            self.assertEqual(paths.update_roots(), (custom,))
            self.assertEqual(paths.deployment_roots()[0], self.root / "data-home" / "backups")

    def test_unsafe_root_does_not_enter_checkout(self):
        with patch.dict(os.environ, {"LOLAPI_UPDATE_HOME": str(self.project / "data" / "updates")}):
            with self.assertRaises(ValueError):
                paths.select_staging(paths.update_home(), paths.update_control_home(), "123", self.target, self.package)

    def test_legacy_resume_and_new_target_selection_no_move(self):
        new, old = paths.update_home(), paths.update_control_home()
        old_stage = old / "release-123-aaaaaaaaaaaa"
        old_stage.mkdir(parents=True)
        part = old_stage / (self.package + ".part")
        part.write_bytes(b"partial")
        self.assertEqual(paths.select_staging(new, old, "123", self.target, self.package), old_stage)
        expected = new / old_stage.name
        self.assertEqual(paths.select_staging(new, old, "123", self.target, self.package, reset=True), expected)
        self.assertEqual(paths.select_staging(new, old, "124", self.target, self.package), new / "release-124-aaaaaaaaaaaa")
        self.assertTrue(part.exists())
        self.assertFalse(new.exists())
        expected.mkdir(parents=True)
        self.assertEqual(paths.select_staging(new, old, "123", self.target, self.package), expected)

    def test_reject_untrusted_release_identity_and_filename(self):
        for release_id, target, package in (("../123", self.target, self.package),
                                              ("123", "bad", self.package),
                                              ("123", self.target, "../package.zip")):
            with self.subTest(release_id=release_id, target=target, package=package), self.assertRaises(ValueError):
                paths.select_staging(paths.update_home(), paths.update_control_home(), release_id, target, package)

    def test_old_state_and_task_markers_survive_path_change(self):
        new, old = paths.update_home(), paths.update_control_home()
        stage = old / "release-123-aaaaaaaaaaaa"
        stage.mkdir(parents=True)
        (stage / "deployment.pid").write_text("4321", encoding="ascii")
        (stage / "deployment.exitcode").write_text("0", encoding="ascii")
        with patch.object(updater, "_UPDATE_HOME", new), patch.object(updater, "_STATE_PATH", old / "update-state.json"):
            updater._write_state({"status": "scheduled", "staging": str(stage), "deployment_pid": 4321})
            self.assertEqual(updater._read_state()["staging"], str(stage))
            self.assertEqual(scheduler._deployment_dir_for_pid(4321), stage)
            self.assertFalse(scheduler.deployment_process_alive(4321))
            other = new / stage.name
            other.mkdir(parents=True)
            (other / "deployment.pid").write_text("4321", encoding="ascii")
            self.assertEqual(scheduler._deployment_dir_for_pid(4321), stage)
            self.assertFalse((new / "update-state.json").exists())
            with patch.object(scheduler, "_is_windows", return_value=True):
                self.assertTrue(scheduler._is_verified_helper_command(["powershell", "-File", str(stage / "Start-VerifiedReleaseUpdate.ps1")])[0])
                self.assertFalse(scheduler._is_verified_helper_command(["powershell", "-File", str(old / "Start-VerifiedReleaseUpdate.ps1")])[0])

    def test_updater_status_reports_exact_manual_directory(self):
        new, old = paths.update_home(), paths.update_control_home()
        release = {"id": 123, "tag_name": "lolapi-aaaaaaaaaaaa"}
        metadata = {"bytes": 100}
        with (patch.object(updater, "_UPDATE_HOME", new),
              patch.object(updater, "_STATE_PATH", old / "update-state.json"),
              patch.object(updater, "_read_token", return_value=""),
              patch.object(updater, "load_build_info", return_value={"commit_sha": "b" * 40}),
              patch.object(updater, "_request_json", return_value=release),
              patch.object(updater, "_select_assets", return_value=({"name": self.package}, {})),
              patch.object(updater, "_load_metadata", return_value=metadata),
              patch.object(updater, "_validate_metadata", return_value=self.target)):
            result = updater.release_update_status()
        self.assertEqual(result["manual_package_directory"], str(new / "release-123-aaaaaaaaaaaa"))
        self.assertEqual(result["update_control_home"], str(old))
        self.assertTrue(result["available"])
        self.assertFalse(new.exists())

    def test_inventory_uses_actual_override_and_never_reads_credentials(self):
        risk = self.root / "risk.db"
        risk.write_bytes(b"private-record")
        Path(str(risk) + "-wal").write_bytes(b"private-wal")
        with patch.dict(os.environ, {"CONTACT_RISK_DB_PATH": str(risk)}):
            result = governance.inventory()
        self.assertEqual(result["contact_risk"]["path"], str(risk))
        self.assertEqual(result["contact_risk"]["bytes"], len(b"private-recordprivate-wal"))
        self.assertNotIn("private-record", json.dumps(result))
        self.assertIn("legacy_updates", result)
        self.assertFalse(paths.update_home().exists())

    def test_helper_passes_new_deployment_roots(self):
        script = updater._helper_script(self.root / "Deploy-FullBugRepairSafe.ps1", self.root / "log")
        self.assertIn('$invoke["BackupRoot"]', script)
        self.assertIn('$invoke["CandidateRoot"]', script)
        self.assertIn(str(paths.deployment_roots()[0]), script)
        self.assertIn(str(paths.deployment_roots()[1]), script)
