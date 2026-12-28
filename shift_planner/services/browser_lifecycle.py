from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

from flask import Flask

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 10
ORPHAN_TIMEOUT_SECONDS = 30 * 60
BROWSER_CLOSE_GRACE_SECONDS = 25


@dataclass
class BrowserLifecycleState:
    last_heartbeat: float | None = None
    monitor_started: bool = False
    shutdown_started: bool = False
    close_timer: threading.Timer | None = None


_state = BrowserLifecycleState()
_lock = threading.Lock()


def _auto_shutdown_enabled(app: Flask) -> bool:
    if app.config.get("TESTING"):
        return False
    return os.getenv("SHIFT_PLANNER_DISABLE_BROWSER_AUTO_SHUTDOWN") != "1"


def record_browser_heartbeat(app: Flask) -> dict[str, Any]:
    now = time.monotonic()
    with _lock:
        _state.last_heartbeat = now
        if _state.close_timer is not None:
            _state.close_timer.cancel()
            _state.close_timer = None
        if not _state.monitor_started and _auto_shutdown_enabled(app):
            app_object = app._get_current_object() if hasattr(app, "_get_current_object") else app
            thread = threading.Thread(
                target=_monitor_heartbeat,
                args=(app_object,),
                name="shiftplanner-browser-heartbeat-monitor",
                daemon=True,
            )
            _state.monitor_started = True
            thread.start()
    return {
        "success": True,
        "shutdown_enabled": _auto_shutdown_enabled(app),
        "orphan_timeout_seconds": ORPHAN_TIMEOUT_SECONDS,
    }


def record_browser_closed(app: Flask) -> dict[str, Any]:
    if not _auto_shutdown_enabled(app):
        return {"success": True, "shutdown_scheduled": False}

    app_object = app._get_current_object() if hasattr(app, "_get_current_object") else app
    scheduled_at = time.monotonic()
    timer = threading.Timer(
        BROWSER_CLOSE_GRACE_SECONDS,
        _shutdown_if_no_new_heartbeat,
        args=(app_object, scheduled_at, "browser-closed"),
    )
    timer.daemon = True
    with _lock:
        if _state.close_timer is not None:
            _state.close_timer.cancel()
        _state.close_timer = timer
    timer.start()
    return {
        "success": True,
        "shutdown_scheduled": True,
        "grace_seconds": BROWSER_CLOSE_GRACE_SECONDS,
    }


def _monitor_heartbeat(app: Flask) -> None:
    while True:
        time.sleep(HEARTBEAT_INTERVAL_SECONDS)
        with _lock:
            last_heartbeat = _state.last_heartbeat
            shutdown_started = _state.shutdown_started
        if shutdown_started:
            return
        if last_heartbeat is None:
            continue
        if _heartbeat_is_orphaned(time.monotonic(), last_heartbeat):
            _shutdown_process(app, "browser-orphan-timeout")
            return


def _heartbeat_is_orphaned(now: float, last_heartbeat: float | None) -> bool:
    if last_heartbeat is None:
        return False
    return now - last_heartbeat >= ORPHAN_TIMEOUT_SECONDS


def _shutdown_if_no_new_heartbeat(app: Flask, scheduled_at: float, reason: str) -> None:
    with _lock:
        last_heartbeat = _state.last_heartbeat
        _state.close_timer = None
    if last_heartbeat is not None and last_heartbeat > scheduled_at:
        return
    _shutdown_process(app, reason)


def _shutdown_process(app: Flask, reason: str) -> None:
    from shift_planner.routes.maintenance import prepare_shutdown

    if not prepare_shutdown(app, reason):
        timer = threading.Timer(10, _shutdown_if_no_new_heartbeat,
                                args=(app, time.monotonic(), reason))
        timer.daemon = True
        timer.start()
        return
    with _lock:
        if _state.shutdown_started:
            return
        _state.shutdown_started = True
    try:
        with app.app_context():
            from shift_planner.services.backup import create_backup_zip

            create_backup_zip(reason=f"application-exit-{reason}")
    except Exception:
        logger.exception("Browser lifecycle shutdown backup failed")
    os._exit(0)


def reset_browser_lifecycle_for_tests() -> None:
    with _lock:
        if _state.close_timer is not None:
            _state.close_timer.cancel()
        _state.last_heartbeat = None
        _state.monitor_started = False
        _state.shutdown_started = False
        _state.close_timer = None
