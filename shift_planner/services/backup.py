from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import zipfile
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import current_app

from shift_planner.db import dispose_database, initialize_database
from shift_planner.services.file_ops import FileBusyError, safe_copy2, safe_replace, safe_unlink

BACKUP_FORMAT_VERSION = 1


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_snapshot(source_path: Path, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(source_path)
    target = sqlite3.connect(target_path)
    try:
        source.backup(target)
        result = target.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"SQLite整合性検査に失敗しました: {result}")
    finally:
        target.close()
        source.close()


def _database_sidecar_paths(database_path: Path) -> list[Path]:
    return [
        database_path,
        Path(f"{database_path}-wal"),
        Path(f"{database_path}-shm"),
    ]


def _check_sqlite_integrity(database_path: Path) -> None:
    connection = sqlite3.connect(database_path)
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"SQLite整合性検査に失敗しました: {result}")
    finally:
        connection.close()


def create_backup_zip(*, reason: str, copy_external: bool = True) -> Path:
    from shift_planner import APP_VERSION
    from shift_planner.services.retention import LOCAL_REASONS, STAMP

    config = current_app.config["APP_CONFIG"]
    config.ensure_directories()
    created = datetime.now()
    timestamp = created.strftime(STAMP)
    output = config.backup_dir / f"shift-backup-{timestamp}.zip"
    with tempfile.TemporaryDirectory(dir=config.sync_work_dir) as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        snapshot = temp_dir / "shift_planner.db"
        _sqlite_snapshot(config.database_path, snapshot)
        manifest: dict[str, Any] = {
            "format_version": BACKUP_FORMAT_VERSION,
            "created_at": created.isoformat(),
            "app_version": APP_VERSION,
            "integrity_checked": True,
            "reason": reason,
            "database_sha256": _sha256(snapshot),
            "database_size": snapshot.stat().st_size,
        }
        manifest_path = temp_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot, "shift_planner.db")
            archive.write(manifest_path, "manifest.json")
    if reason in {"before-restore", "nas-sync"}:
        inspect_backup(output)
    if reason in LOCAL_REASONS:
        prune_backups()
    if copy_external and config.nas_root:
        try:
            target_dir = config.nas_root / "ShiftPlannerBackups"
            target_dir.mkdir(parents=True, exist_ok=True)
            temporary_target = target_dir / f".{output.name}.tmp"
            safe_copy2(output, temporary_target)
            safe_replace(temporary_target, target_dir / output.name)
        except (OSError, FileBusyError):
            # Local backup remains valid. The UI surfaces external copy failures during sync.
            pass
    return output


def inspect_backup(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        if {"manifest.json", "shift_planner.db"} - names:
            raise ValueError("バックアップZIPの必須ファイルがありません")
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        if manifest.get("format_version") != BACKUP_FORMAT_VERSION:
            raise ValueError("未対応のバックアップ形式です")
        with tempfile.TemporaryDirectory() as temp_dir_name:
            database_path = Path(temp_dir_name) / "shift_planner.db"
            database_path.write_bytes(archive.read("shift_planner.db"))
            if _sha256(database_path) != manifest.get("database_sha256"):
                raise ValueError("バックアップのチェックサムが一致しません")
            connection = sqlite3.connect(database_path)
            try:
                result = connection.execute("PRAGMA integrity_check").fetchone()
                if not result or result[0] != "ok":
                    raise ValueError("バックアップDBが破損しています")
            finally:
                connection.close()
        return manifest


def _checkpoint_for_restore(database: Path) -> None:
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=1)
    try:
        busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            raise FileBusyError("DBを使用中です。処理終了後に復元してください。")
    finally:
        connection.close()
    for sidecar in _database_sidecar_paths(database)[1:]:
        if sidecar.exists():
            raise FileBusyError("DBの接続が残っています。終了後に復元してください。")


def restore_backup_zip(
    path: Path, *, before_replace: Callable[[], None] | None = None
) -> dict[str, Any]:
    from shift_planner.services.file_ops import require_local_path

    config = current_app.config["APP_CONFIG"]
    require_local_path(config.database_path)
    require_local_path(config.sync_work_dir)
    manifest = inspect_backup(path)
    with tempfile.TemporaryDirectory(dir=config.sync_work_dir) as temp_dir_name:
        restored_path = Path(temp_dir_name) / "restored.db"
        with zipfile.ZipFile(path) as archive:
            restored_path.write_bytes(archive.read("shift_planner.db"))
        # Backup pruning may remove an older ZIP from the same day, so extraction
        # must finish before creating the safety backup.
        temporary_target = config.database_path.with_name(
            f".{config.database_path.name}.{datetime.now().strftime('%Y%m%d%H%M%S%f')}.restore.tmp"
        )
        database_disposed = False
        replaced = False
        rollback = temporary_target.with_suffix(".rollback")
        try:
            # Prepare and validate the replacement before touching the live DB. If
            # copying fails because another process holds a file, the current DB
            # remains available.
            safe_copy2(restored_path, temporary_target)
            if _sha256(temporary_target) != manifest.get("database_sha256"):
                raise RuntimeError("復元準備中のDBチェックサムがバックアップと一致しません")
            _check_sqlite_integrity(temporary_target)

            dispose_database()
            database_disposed = True
            _checkpoint_for_restore(config.database_path)
            original = _sha256(config.database_path)
            safety_backup = create_backup_zip(reason="before-restore", copy_external=False)
            inspect_backup(safety_backup)
            safe_copy2(config.database_path, rollback)
            if _sha256(rollback) != original:
                raise RuntimeError("復旧用DBの検証に失敗しました。")
            if before_replace:
                before_replace()
            _checkpoint_for_restore(config.database_path)
            if _sha256(config.database_path) != original:
                raise RuntimeError("復元準備中にPC版が更新されました。再確認してください。")
            safe_replace(temporary_target, config.database_path)
            replaced = True
            restored_sha256 = _sha256(config.database_path)
            if restored_sha256 != manifest.get("database_sha256"):
                raise RuntimeError("復元したDBのチェックサムがバックアップと一致しません")
            _check_sqlite_integrity(config.database_path)
            initialize_database(config)
            _check_sqlite_integrity(config.database_path)
            database_disposed = False
            replaced = False
        except Exception:
            if replaced:
                dispose_database()
                for sidecar in _database_sidecar_paths(config.database_path)[1:]:
                    safe_unlink(sidecar, missing_ok=True)
                safe_replace(rollback, config.database_path)
                _check_sqlite_integrity(config.database_path)
            if database_disposed and config.database_path.exists():
                initialize_database(config)
            raise
        finally:
            with suppress(OSError, FileBusyError):
                safe_unlink(temporary_target, missing_ok=True)
            if not replaced:
                with suppress(OSError, FileBusyError):
                    safe_unlink(rollback, missing_ok=True)
    return {
        "success": True,
        "manifest": manifest,
        "database_sha256": manifest.get("database_sha256"),
        "restored_database_sha256": restored_sha256,
        "local_database_path": str(config.database_path),
        "safety_backup": str(safety_backup),
    }


def prune_backups() -> None:
    from shift_planner.services.retention import prune_local_backups

    prune_local_backups(current_app.config["APP_CONFIG"].backup_dir)
