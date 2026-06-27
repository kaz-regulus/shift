from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from flask import Flask

from shift_planner.db import get_session
from shift_planner.models import SyncState
from shift_planner.services.nas_sync import push_workspace


DEBOUNCE_SECONDS = 3.0


@dataclass
class AutoSyncRuntime:
    state: str = "idle"
    last_error: str | None = None
    conflict_dir: str | None = None
    timer: threading.Timer | None = None
    syncing: bool = False
    rerun_requested: bool = False


_runtime = AutoSyncRuntime()
_lock = threading.Lock()


def _configured(app: Flask) -> bool:
    return bool(app.config["APP_CONFIG"].nas_root)


def _sync_state_payload() -> dict[str, Any]:
    session = get_session()
    state = session.get(SyncState, 1)
    if not state:
        return {
            "last_synced_at": None,
            "offline_dirty": False,
            "last_conflict_at": None,
        }
    return {
        "last_synced_at": state.last_synced_at.isoformat() if state.last_synced_at else None,
        "offline_dirty": bool(state.offline_dirty),
        "last_conflict_at": state.last_conflict_at.isoformat() if state.last_conflict_at else None,
    }


def get_auto_sync_status(app: Flask) -> dict[str, Any]:
    configured = _configured(app)
    with _lock:
        runtime_state = _runtime.state
        last_error = _runtime.last_error
        conflict_dir = _runtime.conflict_dir
    if not configured:
        runtime_state = "idle"
    payload = {
        "configured": configured,
        "state": runtime_state,
        "last_error": last_error,
        "conflict_dir": conflict_dir,
    }
    payload.update(_sync_state_payload())
    return payload


def schedule_auto_sync(app: Flask, *, reason: str = "db-change") -> None:
    if not _configured(app):
        return
    app_object = app._get_current_object() if hasattr(app, "_get_current_object") else app
    with _lock:
        if _runtime.state == "conflict":
            return
        if _runtime.syncing:
            _runtime.rerun_requested = True
            return
        if _runtime.timer is not None:
            _runtime.timer.cancel()
        _runtime.state = "pending"
        _runtime.last_error = None
        _runtime.conflict_dir = None
        timer = threading.Timer(DEBOUNCE_SECONDS, _run_auto_sync, args=(app_object, reason))
        timer.daemon = True
        _runtime.timer = timer
        timer.start()


def run_sync_now(app: Flask, *, release_lock: bool = False) -> dict[str, Any]:
    if not _configured(app):
        return {"success": False, "error": "NAS保存先が設定されていません"}
    with _lock:
        if _runtime.syncing:
            _runtime.rerun_requested = True
            return {
                "success": True,
                "queued": True,
                "message": "同期中のため、完了後にもう一度同期します。",
            }
        if _runtime.timer is not None:
            _runtime.timer.cancel()
            _runtime.timer = None
        _runtime.state = "syncing"
        _runtime.last_error = None
        _runtime.conflict_dir = None
        _runtime.syncing = True
        _runtime.rerun_requested = False
    result = _push_with_context(app, release_lock=release_lock, reason="nas-sync")
    should_rerun = _record_result(result)
    if should_rerun:
        schedule_auto_sync(app, reason="rerun")
    return result


def _run_auto_sync(app: Flask, reason: str) -> None:
    with _lock:
        _runtime.timer = None
        if _runtime.syncing:
            _runtime.rerun_requested = True
            return
        _runtime.state = "syncing"
        _runtime.last_error = None
        _runtime.syncing = True
        _runtime.rerun_requested = False
    result = _push_with_context(app, release_lock=False, reason=f"nas-auto-sync-{reason}")
    should_rerun = _record_result(result)
    if should_rerun:
        schedule_auto_sync(app, reason="rerun")


def _push_with_context(app: Flask, *, release_lock: bool, reason: str) -> dict[str, Any]:
    with app.app_context():
        return push_workspace(release_lock=release_lock, reason=reason)


def _record_result(result: dict[str, Any]) -> bool:
    with _lock:
        rerun = _runtime.rerun_requested
        _runtime.syncing = False
        _runtime.rerun_requested = False
        if result.get("success"):
            _runtime.state = "idle"
            _runtime.last_error = None
            _runtime.conflict_dir = None
        elif result.get("conflict"):
            _runtime.state = "conflict"
            _runtime.last_error = str(result.get("error") or "NAS版と競合しています。")
            _runtime.conflict_dir = str(result.get("conflict_dir") or "")
            rerun = False
        elif result.get("offline"):
            _runtime.state = "offline"
            _runtime.last_error = str(result.get("error") or "NASへ接続できないため未同期です。")
            _runtime.conflict_dir = None
        else:
            _runtime.state = "failed"
            _runtime.last_error = str(result.get("error") or "NASへ同期できませんでした。")
            _runtime.conflict_dir = None
    return rerun


def reset_auto_sync_for_tests() -> None:
    with _lock:
        if _runtime.timer is not None:
            _runtime.timer.cancel()
        _runtime.state = "idle"
        _runtime.last_error = None
        _runtime.conflict_dir = None
        _runtime.timer = None
        _runtime.syncing = False
        _runtime.rerun_requested = False
