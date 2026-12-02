"""Canonical paths for application data and update artifacts.

The V3 deployer restores the whole project/data tree. New staging must never
be located in that tree. Existing durable runtime files remain at their
original locations so old releases and rollback see the same data.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOCAL_DATA = PROJECT_ROOT / "data"
LOGS = PROJECT_ROOT / "logs"


def configured_path(key: str, default: Path) -> Path:
    raw = (os.getenv(key) or "").strip()
    return Path(raw or default).expanduser().resolve()


def data_home() -> Path:
    """Home of new deployment artifacts, outside the replaced checkout."""
    return configured_path("LOLAPI_DATA_HOME", PROJECT_ROOT.with_name(PROJECT_ROOT.name + "-data"))


def legacy_update_home() -> Path:
    return (Path(os.getenv("PROGRAMDATA") or PROJECT_ROOT.parent) /
            "LOLDataSystem" / "updates").resolve()


def update_home() -> Path:
    return configured_path("LOLAPI_UPDATE_HOME", data_home() / "updates")


def update_control_home() -> Path:
    # Intentionally shared with the old updater, even after service restart.
    # Explicit pre-existing LOLAPI_UPDATE_HOME retains its old full semantics.
    return configured_path("LOLAPI_UPDATE_HOME", legacy_update_home())


def update_roots(primary=None, control=None) -> tuple[Path, ...]:
    return tuple(dict.fromkeys((
        Path(primary if primary is not None else update_home()).resolve(),
        Path(control if control is not None else update_control_home()).resolve(),
    )))


def legacy_deployment_roots() -> tuple[Path, Path]:
    return (PROJECT_ROOT.with_name(PROJECT_ROOT.name + ".deploy-backups"),
            PROJECT_ROOT.with_name(PROJECT_ROOT.name + ".deploy-candidates"))


def deployment_roots() -> tuple[Path, Path]:
    # V3 moves virtual environments as directories, not cross-volume copies.
    home = data_home()
    try:
        validate_staging_home(home)
        if home.drive.casefold() != PROJECT_ROOT.drive.casefold():
            raise ValueError("different volume")
        backup, candidate = (home / "backups").resolve(), (home / "candidates").resolve()
        staging = update_home()
        for path in (backup, candidate):
            validate_staging_home(path)
            if path.is_relative_to(staging) or staging.is_relative_to(path):
                raise ValueError("overlapping deployment storage")
        if backup == candidate or backup.is_relative_to(candidate) or candidate.is_relative_to(backup):
            raise ValueError("overlapping deployment storage")
        return backup, candidate
    except ValueError:
        return legacy_deployment_roots()


def validate_staging_home(path: Path) -> None:
    """Never stage executable helpers inside the code tree or a volume root."""
    path = path.resolve()
    project = PROJECT_ROOT.resolve()
    if path == path.parent or path == project or path.is_relative_to(project) or project.is_relative_to(path):
        raise ValueError("update staging must be outside the project checkout")


def select_staging(primary: Path, control: Path, release_id: str, target: str,
                   zip_name: str, *, reset=False) -> Path:
    """Reuse only the same target's old download; never move live helper files."""
    if not re.fullmatch(r"[0-9]+", release_id) or not re.fullmatch(r"[0-9a-f]{40}", target):
        raise ValueError("invalid release identity")
    expected = f"LOLDataSystem-full-bug-repair-safe-deploy-{target[:12]}-py311-py314-winps51-v3.zip"
    if zip_name != expected:
        raise ValueError("invalid package filename")
    validate_staging_home(primary)
    name = f"release-{release_id}-{target[:12]}"
    current = primary / name
    old = control / name
    if not reset and current != old and not current.exists() and old.is_dir():
        if (old / zip_name).is_file() or (old / (zip_name + ".part")).is_file():
            # Existing verified ZIP is rechecked by the normal updater.
            # Continue an existing partial in place rather than duplicate it.
            validate_staging_home(control)
            return old
    return current


def asset_paths() -> dict[str, Path]:
    backup, candidate = deployment_roots()
    paths = {
        "image_cache": configured_path("IMAGE_ASSET_CACHE_DIR", LOCAL_DATA / "image-cache"),
        "upstream_snapshots": configured_path("UPSTREAM_SNAPSHOT_DIR", LOCAL_DATA / "upstream_snapshots"),
        "logs": LOGS,
        "updates": update_home(),
        "deployment_backups": backup,
        "deployment_candidates": candidate,
        "diagnostics": PROJECT_ROOT / "diagnostics",
        "service_quality": LOCAL_DATA / "service-quality.db",
        "contact_risk": configured_path("CONTACT_RISK_DB_PATH", LOCAL_DATA / "contact_risk.db"),
        "storage_history": LOCAL_DATA / "storage-governance.json",
        "file_watch_state": configured_path("TARGET_FILE_WATCH_STATE_PATH", LOCAL_DATA / "target-file-watch-state.json"),
        "file_watch_config": configured_path("TARGET_FILE_WATCH_CONFIG_PATH", PROJECT_ROOT / "config" / "target-file-watch.json"),
        "parser_config": configured_path("INTERFACE_PARSER_CENTER_PATH", PROJECT_ROOT / "config" / "interface-parser-center.json"),
        "dynamic_config": configured_path("DYNAMIC_QUERY_PROVIDERS_PATH",
            (PROJECT_ROOT / "config" / "dynamic-query-providers.json")
            if (PROJECT_ROOT / "config" / "dynamic-query-providers.json").is_file()
            else (PROJECT_ROOT / "config" / "dynamic-query-providers.default.json")),
        "main_config": PROJECT_ROOT / "ops" / "app_env.local.ps1",
        "monitor_config": Path(os.getenv("LANZOU_MONITOR_CONFIG") or PROJECT_ROOT / "lanzou_update_push_api_server" / "config.json").resolve(),
        "so1_session": PROJECT_ROOT / ".so1_state.json",
        "so1_token": PROJECT_ROOT / ".so1_token.txt",
        "browser_runtime": configured_path("PLAYWRIGHT_BROWSERS_PATH", PROJECT_ROOT / "ms-playwright"),
    }
    old_backup, old_candidate = legacy_deployment_roots()
    if backup != old_backup:
        paths["legacy_deployment_backups"] = old_backup
    if candidate != old_candidate:
        paths["legacy_deployment_candidates"] = old_candidate
    return paths


def layout_summary() -> dict:
    return {"project_root": str(PROJECT_ROOT), "local_data": str(LOCAL_DATA),
            "deployment_data_home": str(data_home()), "update_home": str(update_home()),
            "update_control_home": str(update_control_home()),
            "data_home_override": bool((os.getenv("LOLAPI_DATA_HOME") or "").strip()),
            "update_home_override": bool((os.getenv("LOLAPI_UPDATE_HOME") or "").strip()),
            "backup_home": str(deployment_roots()[0]), "candidate_home": str(deployment_roots()[1]),
            "migration": "new_deployment_artifacts_only",
            "legacy_durable_data_preserved": True}
