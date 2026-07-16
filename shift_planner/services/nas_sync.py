from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import current_app

from shift_planner.services.backup import create_backup_zip, inspect_backup, restore_backup_zip
from shift_planner.services.file_ops import FileBusyError, safe_copy2, safe_replace, safe_unlink


DATA_DIR_NAME = "ShiftPlannerData"
CURRENT_NAME = "current.zip"
STATE_NAME = "sync-state.json"
LOCK_NAME = "edit.lock"


def _sync_paths() -> tuple[Path, Path, Path]:
    config = current_app.config["APP_CONFIG"]
    if not config.nas_root:
        raise ValueError("NAS同期フォルダが設定されていません")
    root = config.nas_root / DATA_DIR_NAME
    return root, root / CURRENT_NAME, root / "history"


def _state_path() -> Path:
    config = current_app.config["APP_CONFIG"]
    return config.data_dir / STATE_NAME


def _snapshot_id(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    safe_replace(temporary, path)


def _read_local_state() -> dict[str, Any]:
    return _read_json(_state_path())


def _write_local_state(payload: dict[str, Any]) -> None:
    allowed_keys = {
        "last_remote_snapshot_id",
        "last_pushed_at",
        "last_pulled_at",
        "last_error",
    }
    normalized = {key: payload.get(key) for key in allowed_keys if key in payload}
    _write_json(_state_path(), normalized)


def _remember_last_error(error: Exception) -> None:
    try:
        state = _read_local_state()
        _write_local_state({**state, "last_error": str(error)})
    except Exception:
        pass


def _remote_snapshot_id(current_path: Path) -> str | None:
    if not current_path.exists():
        return None
    return _snapshot_id(current_path)


def _remote_updated_at(current_path: Path) -> str | None:
    if not current_path.exists():
        return None
    return datetime.fromtimestamp(current_path.stat().st_mtime).isoformat()


def _remote_changed(remote_snapshot_id: str | None, state: dict[str, Any]) -> bool:
    if not remote_snapshot_id:
        return False
    return remote_snapshot_id != state.get("last_remote_snapshot_id")


def _history_name() -> str:
    return f"current-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.zip"


def sync_status() -> dict[str, Any]:
    config = current_app.config["APP_CONFIG"]
    try:
        root, current_path, _ = _sync_paths()
    except ValueError:
        return {
            "configured": False,
            "state": "idle",
            "remote_snapshot_id": None,
            "last_pushed_at": None,
            "last_pulled_at": None,
            "last_error": None,
            "remote_changed": False,
            "local_database_path": str(config.database_path),
            "data_root": None,
            "remote_current_updated_at": None,
        }

    state = _read_local_state()
    remote_id = None
    remote_updated_at = None
    remote_error = None
    try:
        remote_id = _remote_snapshot_id(current_path)
        remote_updated_at = _remote_updated_at(current_path)
    except OSError as error:
        remote_error = str(error)

    return {
        "configured": True,
        "state": "idle" if not remote_error else "offline",
        "remote_snapshot_id": remote_id,
        "remote_current_updated_at": remote_updated_at,
        "last_pushed_at": state.get("last_pushed_at"),
        "last_pulled_at": state.get("last_pulled_at"),
        "last_error": remote_error or state.get("last_error"),
        "remote_changed": _remote_changed(remote_id, state),
        "data_root": str(root),
        "local_database_path": str(config.database_path),
    }


def has_edit_lock() -> bool:
    """互換用。新しいNAS同期では編集ロックを使わない。"""

    return True


def acquire_workspace() -> dict[str, Any]:
    """互換用。編集開始は廃止し、NASから読込へ案内する。"""

    return {
        **sync_status(),
        "success": True,
        "message": "編集ロックは廃止しました。必要な場合は「NASから読込」を使用してください。",
    }


def pull_workspace() -> dict[str, Any]:
    try:
        _, current_path, _ = _sync_paths()
        if not current_path.exists():
            return {"success": False, "error": "NAS上に共有スナップショットがありません"}

        manifest = inspect_backup(current_path)
        restore_result = restore_backup_zip(current_path)
        snapshot_id = _snapshot_id(current_path)
        state = _read_local_state()
        pulled_at = datetime.now().isoformat()
        _write_local_state(
            {
                **state,
                "last_remote_snapshot_id": snapshot_id,
                "last_pulled_at": pulled_at,
                "last_error": None,
            }
        )
        return {
            **sync_status(),
            "success": True,
            "snapshot_id": snapshot_id,
            "manifest": manifest,
            "database_sha256": manifest.get("database_sha256"),
            "local_database_path": restore_result.get("local_database_path"),
            "safety_backup": restore_result.get("safety_backup"),
            "pulled_at": pulled_at,
            "message": "NASから読み込みました。画面を再読み込みします。",
        }
    except Exception as error:
        _remember_last_error(error)
        return {"success": False, "error": str(error)}


def push_workspace(
    *,
    force: bool = False,
    release_lock: bool = False,
    reason: str = "nas-sync",
) -> dict[str, Any]:
    del release_lock
    try:
        root, current_path, history_dir = _sync_paths()
        state = _read_local_state()
        remote_id = _remote_snapshot_id(current_path)
        if _remote_changed(remote_id, state) and not force:
            return {
                "success": False,
                "remote_changed": True,
                "remote_snapshot_id": remote_id,
                "error": "NAS版が前回読込後に更新されています。",
            }

        backup = create_backup_zip(reason=reason, copy_external=False)
        inspect_backup(backup)
        root.mkdir(parents=True, exist_ok=True)
        if current_path.exists():
            history_dir.mkdir(parents=True, exist_ok=True)
            safe_copy2(current_path, history_dir / _history_name())

        with tempfile.NamedTemporaryFile(
            dir=root, prefix=".current-", suffix=".tmp", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
        try:
            safe_copy2(backup, temporary_path)
            safe_replace(temporary_path, current_path)
        finally:
            try:
                safe_unlink(temporary_path, missing_ok=True)
            except FileBusyError:
                pass

        snapshot_id = _snapshot_id(current_path)
        pushed_at = datetime.now().isoformat()
        _write_local_state(
            {
                **state,
                "last_remote_snapshot_id": snapshot_id,
                "last_pushed_at": pushed_at,
                "last_error": None,
            }
        )
        return {
            **sync_status(),
            "success": True,
            "snapshot_id": snapshot_id,
            "pushed_at": pushed_at,
            "message": "NASへ保存しました。",
        }
    except Exception as error:
        _remember_last_error(error)
        return {
            "success": False,
            "offline": isinstance(error, (OSError, FileBusyError)),
            "error": str(error),
        }


def release_workspace() -> dict[str, Any]:
    return {
        **sync_status(),
        "success": True,
        "message": "編集ロックは廃止しました。終了操作は不要です。",
    }


def force_unlock() -> dict[str, Any]:
    try:
        root, _, history_dir = _sync_paths()
        lock_path = root / LOCK_NAME
        if lock_path.exists():
            history_dir.mkdir(parents=True, exist_ok=True)
            safe_copy2(
                lock_path,
                history_dir / f"old-edit-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.lock",
            )
            safe_unlink(lock_path)
        return {
            **sync_status(),
            "success": True,
            "message": "旧方式の編集ロックを退避しました。",
        }
    except Exception as error:
        return {"success": False, "error": str(error)}


def resolve_conflict(choice: str, conflict_dir: Path) -> dict[str, Any]:
    choice = choice.strip().lower()
    if choice not in {"local", "nas"}:
        return {"success": False, "error": "choiceはlocalまたはnasです"}
    selected = conflict_dir / f"{choice}-version.zip"
    other = conflict_dir / ("nas-version.zip" if choice == "local" else "local-version.zip")
    if not selected.exists() or not other.exists():
        return {"success": False, "error": "競合復旧ファイルが見つかりません"}
    if choice == "nas":
        restore_backup_zip(selected)
    else:
        root, current_path, _ = _sync_paths()
        root.mkdir(parents=True, exist_ok=True)
        temporary = root / ".current-conflict.tmp"
        safe_copy2(selected, temporary)
        safe_replace(temporary, current_path)
    return {
        "success": True,
        "selected": choice,
        "preserved": str(other),
    }
