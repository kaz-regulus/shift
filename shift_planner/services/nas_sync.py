from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import socket
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import current_app

from shift_planner.db import get_session
from shift_planner.models import SyncState
from shift_planner.services.backup import create_backup_zip, inspect_backup, restore_backup_zip


def _sync_paths() -> tuple[Path, Path, Path]:
    config = current_app.config["APP_CONFIG"]
    if not config.nas_root:
        raise ValueError("NAS保存先が設定されていません")
    root = config.nas_root / "ShiftPlannerData"
    return root, root / "current.zip", root / "edit.lock"


def _snapshot_id(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _state() -> SyncState:
    session = get_session()
    state = session.get(SyncState, 1)
    if not state:
        state = SyncState(id=1)
        session.add(state)
        session.commit()
    return state


def _lock_payload() -> dict[str, Any]:
    return {
        "host": socket.gethostname(),
        "user": os.getenv("USERNAME") or os.getenv("USER"),
        "pid": os.getpid(),
        "platform": platform.platform(),
        "acquired_at": datetime.now().isoformat(),
    }


def acquire_workspace() -> dict[str, Any]:
    config = current_app.config["APP_CONFIG"]
    try:
        root, current_path, lock_path = _sync_paths()
        root.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(_lock_payload(), ensure_ascii=False, indent=2).encode("utf-8")
        try:
            descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            with os.fdopen(descriptor, "wb") as lock_file:
                lock_file.write(payload)
        except FileExistsError:
            existing = json.loads(lock_path.read_text(encoding="utf-8"))
            return {
                "success": False,
                "error": "別PCまたは別プロセスが編集中です",
                "lock": existing,
            }
        state = _state()
        was_offline_dirty = state.offline_dirty
        base_snapshot_id = state.base_snapshot_id
        if current_path.exists():
            remote_id = _snapshot_id(current_path)
            if was_offline_dirty and base_snapshot_id not in {None, remote_id}:
                lock_path.unlink(missing_ok=True)
                return {
                    "success": False,
                    "conflict": True,
                    "error": "オフライン編集中にNAS版も更新されています",
                    "local_base": base_snapshot_id,
                    "remote": remote_id,
                }
            inspect_backup(current_path)
            if not was_offline_dirty:
                restore_backup_zip(current_path)
                state = _state()
            state.base_snapshot_id = remote_id
            state.local_snapshot_id = remote_id
        state.offline_dirty = False
        state.last_synced_at = datetime.now()
        get_session().commit()
        return {
            "success": True,
            "offline": False,
            "base_snapshot_id": state.base_snapshot_id,
        }
    except OSError as error:
        state = _state()
        state.offline_dirty = True
        get_session().commit()
        return {
            "success": True,
            "offline": True,
            "warning": f"NASへ接続できないためオフライン編集を開始します: {error}",
            "local_database": str(config.database_path),
        }
    except OSError as error:
        state = _state()
        state.offline_dirty = True
        get_session().commit()
        return {
            "success": False,
            "offline": True,
            "error": f"NASへ接続できないため未同期です: {error}",
        }
    except Exception as error:
        return {"success": False, "error": str(error)}


def push_workspace(*, release_lock: bool = True, reason: str = "nas-sync") -> dict[str, Any]:
    try:
        root, current_path, lock_path = _sync_paths()
        state = _state()
        remote_id = _snapshot_id(current_path) if current_path.exists() else None
        if (
            current_path.exists()
            and state.base_snapshot_id
            and remote_id != state.base_snapshot_id
        ):
            state.last_conflict_at = datetime.now()
            get_session().commit()
            conflict_dir = root / "conflicts" / datetime.now().strftime("%Y%m%d-%H%M%S")
            conflict_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(current_path, conflict_dir / "nas-version.zip")
            local_backup = create_backup_zip(reason="sync-conflict-local", copy_external=False)
            shutil.copy2(local_backup, conflict_dir / "local-version.zip")
            return {
                "success": False,
                "conflict": True,
                "error": "NAS版が基点から変更されています。採用する版を選択してください",
                "conflict_dir": str(conflict_dir),
            }
        backup = create_backup_zip(reason=reason, copy_external=False)
        inspect_backup(backup)
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=root, prefix=".current-", suffix=".tmp", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
        try:
            shutil.copy2(backup, temporary_path)
            temporary_path.replace(current_path)
        finally:
            temporary_path.unlink(missing_ok=True)
        snapshot_id = _snapshot_id(current_path)
        state.base_snapshot_id = snapshot_id
        state.local_snapshot_id = snapshot_id
        state.offline_dirty = False
        state.last_synced_at = datetime.now()
        get_session().commit()
        if release_lock:
            lock_path.unlink(missing_ok=True)
        return {"success": True, "snapshot_id": snapshot_id}
    except Exception as error:
        return {"success": False, "error": str(error)}


def force_unlock() -> dict[str, Any]:
    try:
        root, current_path, lock_path = _sync_paths()
        archive = root / "stale-locks"
        archive.mkdir(parents=True, exist_ok=True)
        if lock_path.exists():
            shutil.copy2(
                lock_path,
                archive / f"edit-{datetime.now().strftime('%Y%m%d-%H%M%S')}.lock",
            )
            lock_path.unlink()
        if current_path.exists():
            inspect_backup(current_path)
        return {"success": True}
    except Exception as error:
        return {"success": False, "error": str(error)}


def resolve_conflict(choice: str, conflict_dir: Path) -> dict[str, Any]:
    choice = choice.strip().lower()
    if choice not in {"local", "nas"}:
        return {"success": False, "error": "choiceはlocalまたはnasです"}
    selected = conflict_dir / f"{choice}-version.zip"
    other = conflict_dir / ("nas-version.zip" if choice == "local" else "local-version.zip")
    if not selected.exists() or not other.exists():
        return {"success": False, "error": "競合候補ファイルが見つかりません"}
    if choice == "nas":
        restore_backup_zip(selected)
    else:
        root, current_path, _ = _sync_paths()
        temporary = root / ".current-conflict.tmp"
        shutil.copy2(selected, temporary)
        temporary.replace(current_path)
    return {
        "success": True,
        "selected": choice,
        "preserved": str(other),
    }
