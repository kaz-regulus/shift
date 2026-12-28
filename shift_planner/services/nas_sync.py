from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from threading import RLock
from uuid import uuid4
from functools import wraps
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import current_app

from shift_planner.services.backup import create_backup_zip, inspect_backup, restore_backup_zip
from shift_planner.services.file_ops import (
    FileBusyError, exclusive_file, require_local_path, safe_copy2, safe_replace, safe_unlink,
)


DATA_DIR_NAME = "ShiftPlannerData"
CURRENT_NAME = "current.zip"
STATE_NAME = "sync-state.json"
LOCK_NAME = "edit.lock"
UNSPECIFIED = object()
GUARD_NAME = ".sync-in-progress"
_owner = ContextVar[tuple[Path, str]]("sync_owner")
_status_lock = RLock()


class _RemoteChanged(Exception):
    pass


def _local_digest() -> str:
    # Compare fresh SQLite backups, including committed WAL pages, not live file bytes.
    config = current_app.config["APP_CONFIG"]
    with tempfile.TemporaryDirectory(dir=config.sync_work_dir) as directory:
        path = Path(directory) / "local.db"
        uri = config.database_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(path)) as db:
            source.backup(db)
        return _snapshot_id(path)


def _local_changed(state: dict[str, Any]) -> bool | None:
    baseline = state.get("local_digest")
    if not baseline:
        return None
    try:
        return _local_digest() != baseline
    except (OSError, sqlite3.Error):
        return None


def _verify_owner() -> None:
    path, owner = _owner.get()
    if (_sync_paths()[0] != path.parent.parent or _read_json(path).get("owner") != owner
            or (path.parent.parent / LOCK_NAME).exists()):
        raise FileBusyError("NAS同期の所有権を確認できません。操作を中止しました。")


def _phase(stage: str, **details: Any) -> None:
    _verify_owner()
    path, _ = _owner.get()
    _write_json(path, {**_read_json(path), "stage": stage, **details})


def _recover_guard(guard: Path) -> None:
    # Only a v2 writer holds .sync.lock for its entire operation. Legacy empty
    # guards cannot be distinguished from a live old client.
    if guard.is_symlink() or guard.is_junction():
        raise FileBusyError("同期記録を確認できません。")
    path = guard / "owner.json"
    info = _read_json(path)
    if (not isinstance(info, dict) or info.get("protocol") != 2
            or not isinstance(info.get("owner"), str)
            or set(guard.iterdir()) != {path}):
        raise FileBusyError("NAS同期中または旧版の中断記録があります。他PCの利用状況を確認してください。")
    current = guard.parent / CURRENT_NAME
    remote = _remote_snapshot_id(current)
    phase = info.get("stage")
    valid = phase == "start"
    if phase in ("downloading", "restoring"):
        valid = remote == info.get("snapshot_id") and remote is not None
    if phase in ("uploading", "history", "replacing"):
        valid = remote == info.get("previous") or (
            phase == "replacing" and remote == info.get("snapshot_id"))
    if not valid:
        raise FileBusyError("中断後に共有版が変わりました。共有版と履歴を確認してください。")
    if remote:
        try:
            inspect_backup(current)
        except Exception as exc:
            raise FileBusyError("中断後の共有版を検証できません。履歴を確認してください。") from exc
    if _read_json(path) != info or _remote_snapshot_id(current) != remote:
        raise FileBusyError("共有版が更新されました。再確認してください。")
    # Preserve the interrupted operation as evidence; never replay its write.
    guard.rename(guard.parent / (".interrupted-" + uuid4().hex))


@contextmanager
def _sync_guard(root: Path, operation: str):
    guard = root / GUARD_NAME
    with exclusive_file(root / ".sync.lock"):
        if operation != "force_unlock" and (root / LOCK_NAME).exists():
            raise FileBusyError("旧版の編集ロックがあります。利用状況を確認してください。")
        try:
            guard.mkdir()
        except FileExistsError:
            _recover_guard(guard)
            guard.mkdir()
        owner = uuid4().hex
        path = guard / "owner.json"
        token = _owner.set((path, owner))
        try:
            _write_json(path, dict(owner=owner, operation=operation, stage="start", protocol=2,
                                   started_at=datetime.now().isoformat()))
            yield
        finally:
            _owner.reset(token)
            try:
                if _read_json(path).get("owner") == owner:
                    path.unlink()
                    guard.rmdir()
            except (OSError, ValueError) as error:
                _remember_last_error(error)


def _exclusive_sync(operation):
    @wraps(operation)
    def run(*args, **kwargs):
        try:
            root, _, _ = _sync_paths()
            root.mkdir(parents=True, exist_ok=True)
            config = current_app.config["APP_CONFIG"]
            require_local_path(config.database_path)
            require_local_path(config.sync_work_dir)
            with _sync_guard(root, operation.__name__):
                return operation(*args, **kwargs)
        except FileBusyError as error:
            return {"success": False, "busy": True, "error": str(error)}
        except (OSError, ValueError) as error:
            return {"success": False, "offline": True, "error": str(error)}
        finally:
            with _status_lock:
                current_app.extensions.pop("nas_display", None)
    return run


def _conflict(remote_id: str | None) -> dict[str, Any]:
    return {
        "success": False,
        "remote_changed": True,
        "remote_snapshot_id": remote_id,
        "error": "NAS版が変更されています。再確認してください。",
    }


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
        "local_digest",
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
    try:
        return _snapshot_id(current_path)
    except FileNotFoundError:
        return None


def _remote_updated_at(current_path: Path) -> str | None:
    if not current_path.exists():
        return None
    return datetime.fromtimestamp(current_path.stat().st_mtime).isoformat()


def _remote_changed(remote_snapshot_id: str | None, state: dict[str, Any]) -> bool:
    return remote_snapshot_id != state.get("last_remote_snapshot_id")


def _history_name() -> str:
    return f"current-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.zip"


def _stamp(path: Path):
    try:
        stat = path.stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except FileNotFoundError:
        return None


def sync_status(*, fresh: bool = False) -> dict[str, Any]:
    """Coalesce display polls only; mutations independently hash the actual files."""
    config = current_app.config["APP_CONFIG"]
    if not config.nas_root:
        return _status()
    require_local_path(config.database_path)
    require_local_path(config.sync_work_dir)
    root, current, _ = _sync_paths()
    db = config.database_path
    with _status_lock:
        try:
            key = (current, db, _stamp(current), _stamp(db), _stamp(Path(f"{db}-wal")),
                   _stamp(_state_path()), _stamp(root / GUARD_NAME), _stamp(root / LOCK_NAME))
        except OSError:
            return _status()
        cached = current_app.extensions.get("nas_display")
        if not fresh and cached and cached[0] == key and time.monotonic() < cached[1]:
            return cached[2].copy()
        result = _status()
        if result["state"] == "idle" and not key[-2] and not key[-1]:
            current_app.extensions["nas_display"] = key, time.monotonic() + 1, result.copy()
        return result


def _status() -> dict[str, Any]:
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
            "local_changed": None,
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
        if _owner.get(None) is None and ((root / GUARD_NAME).exists() or (root / LOCK_NAME).exists()):
            remote_error = "NAS同期中または中断記録があります。共有版と履歴を確認してください。"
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
        "local_changed": _local_changed(state),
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


@_exclusive_sync
def pull_workspace(
    *, expected_remote_snapshot_id: object = UNSPECIFIED,
    expected_local_digest: object = UNSPECIFIED,
) -> dict[str, Any]:
    try:
        _, current_path, _ = _sync_paths()
        snapshot_id = _remote_snapshot_id(current_path)
        if expected_remote_snapshot_id is not UNSPECIFIED and expected_remote_snapshot_id != snapshot_id:
            return _conflict(snapshot_id)
        if not snapshot_id:
            return {"success": False, "error": "NAS上に共有スナップショットがありません"}

        state = _read_local_state()
        config = current_app.config["APP_CONFIG"]
        before = _local_digest()
        if expected_local_digest is not UNSPECIFIED and expected_local_digest != before:
            raise ValueError("PC版が変更されています。再確認してください。")
        _phase("downloading", snapshot_id=snapshot_id, local_before=before)

        def check_before_restore() -> None:
            _phase("restoring", database_sha256=manifest["database_sha256"])
            if before != _local_digest():
                raise ValueError("PC版が変更されています。再確認してください。")
            latest = _remote_snapshot_id(current_path)
            if snapshot_id != latest:
                raise _RemoteChanged(latest)
            _verify_owner()

        with tempfile.TemporaryDirectory(dir=config.sync_work_dir) as directory:
            staged = Path(directory) / CURRENT_NAME
            safe_copy2(current_path, staged)
            if _snapshot_id(staged) != snapshot_id:
                return _conflict(_remote_snapshot_id(current_path))
            manifest = inspect_backup(staged)
            restore_result = restore_backup_zip(staged, before_replace=check_before_restore)
        pulled_at = datetime.now().isoformat()
        _write_local_state(
            {
                **state,
                "last_remote_snapshot_id": snapshot_id,
                "last_pulled_at": pulled_at,
                "local_digest": _local_digest(),
                "last_error": None,
            }
        )
        return {
            **sync_status(fresh=True),
            "success": True,
            "snapshot_id": snapshot_id,
            "manifest": manifest,
            "database_sha256": manifest.get("database_sha256"),
            "local_database_path": restore_result.get("local_database_path"),
            "safety_backup": restore_result.get("safety_backup"),
            "pulled_at": pulled_at,
            "message": "NASから読み込みました。画面を再読み込みします。",
        }
    except _RemoteChanged as error:
        return _conflict(error.args[0])
    except Exception as error:
        _remember_last_error(error)
        return {"success": False, "error": str(error)}


def _publish(backup: Path, snapshot_id: str, remote_id: str | None, local_digest: str) -> None:
    root, current, history_dir = _sync_paths()
    _phase("uploading", snapshot_id=snapshot_id, previous=remote_id, local_digest=local_digest)
    with tempfile.NamedTemporaryFile(dir=root, prefix=".current-", suffix=".tmp", delete=False) as f:
        staged = Path(f.name)
    try:
        safe_copy2(backup, staged)
        if _snapshot_id(staged) != snapshot_id:
            raise ValueError("NAS保存前の検証に失敗しました。")
        latest = _remote_snapshot_id(current)
        if latest != remote_id:
            raise _RemoteChanged(latest)
        if remote_id:
            history_dir.mkdir(parents=True, exist_ok=True)
            history = history_dir / _history_name()
            _phase("history", history=history.name)
            temporary_history = history.with_suffix(".tmp")
            try:
                safe_copy2(current, temporary_history)
                if _snapshot_id(temporary_history) != remote_id:
                    raise ValueError("NAS履歴の検証に失敗しました。")
                if history.exists():
                    raise ValueError("同名のNAS履歴があります。再確認してください。")
                safe_replace(temporary_history, history)
            finally:
                safe_unlink(temporary_history, missing_ok=True)
        _phase("replacing")
        if _local_digest() != local_digest:
            raise ValueError("PC版が変更されています。再確認してください。")
        latest = _remote_snapshot_id(current)
        if latest != remote_id:
            raise _RemoteChanged(latest)
        _verify_owner()
        safe_replace(staged, current)
        if _remote_snapshot_id(current) != snapshot_id:
            raise ValueError("NAS置換後の確認に失敗しました。共有版と履歴を確認してください。")
    finally:
        safe_unlink(staged, missing_ok=True)


@_exclusive_sync
def push_workspace(
    *,
    expected_remote_snapshot_id: object = UNSPECIFIED,
    force: bool = False,
    release_lock: bool = False,
    reason: str = "nas-sync",
) -> dict[str, Any]:
    del release_lock
    try:
        _, current_path, _ = _sync_paths()
        state = _read_local_state()
        remote_id = _remote_snapshot_id(current_path)
        if expected_remote_snapshot_id is not UNSPECIFIED and expected_remote_snapshot_id != remote_id:
            return _conflict(remote_id)
        if _remote_changed(remote_id, state) and not force:
            return _conflict(remote_id)

        backup = create_backup_zip(reason=reason, copy_external=False)
        manifest = inspect_backup(backup)
        snapshot_id = _snapshot_id(backup)
        _publish(backup, snapshot_id, remote_id, manifest["database_sha256"])

        from shift_planner.services.retention import prune_nas_history
        prune_nas_history(_sync_paths()[2])
        pushed_at = datetime.now().isoformat()
        _write_local_state(
            {
                **state,
                "last_remote_snapshot_id": snapshot_id,
                "last_pushed_at": pushed_at,
                "local_digest": manifest["database_sha256"],
                "last_error": None,
            }
        )
        return {
            **sync_status(fresh=True),
            "success": True,
            "snapshot_id": snapshot_id,
            "pushed_at": pushed_at,
            "message": "NASへ保存しました。",
        }
    except _RemoteChanged as error:
        return _conflict(error.args[0])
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


@_exclusive_sync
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


@_exclusive_sync
def resolve_conflict(choice: str, conflict_dir: Path) -> dict[str, Any]:
    choice = choice.strip().lower()
    if choice not in {"local", "nas"}:
        return {"success": False, "error": "choiceはlocalまたはnasです"}
    selected = conflict_dir / f"{choice}-version.zip"
    other = conflict_dir / ("nas-version.zip" if choice == "local" else "local-version.zip")
    if not selected.exists() or not other.exists():
        return {"success": False, "error": "競合復旧ファイルが見つかりません"}
    _, current, _ = _sync_paths()
    expected = _snapshot_id(conflict_dir / "nas-version.zip")
    baseline = _remote_snapshot_id(current)
    if baseline != expected and not (choice == "nas" and baseline is None):
        return _conflict(baseline)
    local = _local_digest()
    try:
        def verify() -> None:
            latest = _remote_snapshot_id(current)
            if baseline != latest:
                raise _RemoteChanged(latest)
            if _local_digest() != local:
                raise ValueError("PC版が変更されています。再確認してください。")
            _verify_owner()

        verify()
        with tempfile.TemporaryDirectory(dir=current_app.config["APP_CONFIG"].sync_work_dir) as work:
            staged = Path(work) / CURRENT_NAME
            safe_copy2(selected, staged)
            manifest = inspect_backup(staged)
            if choice == "nas":
                if _snapshot_id(staged) != expected:
                    raise ValueError("競合復旧ファイルが変更されました。")
                restore_backup_zip(staged, before_replace=verify)
            else:
                if manifest["database_sha256"] != local:
                    raise ValueError("PC版が変更されています。再確認してください。")
                _publish(staged, _snapshot_id(staged), expected, local)
    except _RemoteChanged as error:
        return _conflict(error.args[0])
    except Exception as error:
        return {"success": False, "error": str(error)}
    return {
        "success": True,
        "selected": choice,
        "preserved": str(other),
    }
