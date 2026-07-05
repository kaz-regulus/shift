from __future__ import annotations

from typing import Any

from flask import Flask

from shift_planner.services.nas_sync import push_workspace, sync_status


DEBOUNCE_SECONDS = 3.0


def _configured(app: Flask) -> bool:
    return bool(app.config["APP_CONFIG"].nas_root)


def get_auto_sync_status(app: Flask) -> dict[str, Any]:
    with app.app_context():
        return sync_status()


def schedule_auto_sync(app: Flask, *, reason: str = "db-change") -> None:
    """互換用。新方式では保存後の自動NAS公開は行わない。"""

    del app, reason


def run_sync_now(app: Flask, *, release_lock: bool = False, force: bool = False) -> dict[str, Any]:
    del release_lock
    if not _configured(app):
        return {"success": False, "error": "NAS同期フォルダが設定されていません"}
    with app.app_context():
        return push_workspace(force=force, reason="nas-sync")


def reset_auto_sync_for_tests() -> None:
    return None
