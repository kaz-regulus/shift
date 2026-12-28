"""Coordinate browser activity, background tasks and the external supervisor."""
import json
import os
import platform
import re
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from flask import Blueprint, current_app, g, jsonify, request

from shift_planner import APP_VERSION, UPDATE_CHANNEL
from shift_planner.services import retention, update_manager as updates
from shift_planner.services.backup import create_backup_zip, inspect_backup
from shift_planner.services.file_ops import FileBusyError

bp = Blueprint("maintenance", __name__, url_prefix="/api/maintenance")


def _searching():
    from shift_planner.services.generation_jobs import generation_running
    from shift_planner.services.diagnostic_jobs import diagnostic_running
    return generation_running() or diagnostic_running()


class Gate:
    def __init__(self):
        self.lock = threading.RLock()
        self.active = 0
        self.exclusive = False
        self.closing = False
        self.tabs = {}
        self.approved = None
        self.last_close_dirty = False

    def busy(self):
        return (self.active or self.closing or _searching()
                or any(dirty or time.monotonic() - stamp > 45
                       for dirty, stamp in self.tabs.values()))


def record(root, component, status):
    # Fixed codes only. Never store exception messages or request contents.
    try:
        path = root / "maintenance-events.jsonl"
        with _events_lock:
            if path.exists() and path.stat().st_size > 256000:
                path.replace(path.with_suffix(".previous"))
            with path.open("a", encoding="utf-8") as out:
                out.write(json.dumps([int(time.time()), component, status]) + "\n")
    except OSError:
        pass


_events_lock = threading.Lock()
COMPONENTS = {"sync", "backup", "update", "startup", "database", "generation", "api"}


def install_maintenance(app):
    gate = Gate()
    app.extensions["maintenance"] = gate
    app.register_blueprint(bp)

    @app.before_request
    def enter():
        path = request.path
        if path == "/api/health":
            return
        probe = app.config.get("LAUNCH_PROBE")
        if probe and not app.config.get("LAUNCH_READY"):
            try:
                state = json.loads((app.config["APP_CONFIG"].data_dir / "launcher-state.json").read_bytes())
                if state.get("probe") != probe or state.get("status") != "ready":
                    return jsonify(error="起動確認中です"), 503
                app.config["LAUNCH_READY"] = True
            except (ValueError, OSError):
                return jsonify(error="起動状態を確認できません"), 503
        with gate.lock:
            if gate.closing:
                return jsonify(error="終了準備中です"), 409
            if path in ("/api/browser/heartbeat", "/api/browser/closed"):
                body = request.get_json(silent=True)
                if isinstance(body, dict) and re.fullmatch("[0-9a-f]{32}", str(body.get("tab_id"))):
                    dirty = body.get("dirty") is not False or body.get("busy") is not False
                    if path.endswith("/closed"):
                        gate.tabs.pop(body["tab_id"], None)
                        gate.last_close_dirty |= dirty
                    else:
                        gate.tabs[body["tab_id"]] = (dirty, time.monotonic())
                return
            if not path.startswith("/api/") or path in (
                "/api/maintenance/status", "/api/maintenance/update", "/api/maintenance/report"
            ):
                return
            exclusive = path in ("/api/sync/pull", "/api/sync/resolve-conflict",
                                 "/api/restore", "/api/settings/restore-initial")
            if gate.exclusive or (exclusive and (gate.active or _searching())):
                return jsonify(error="他の処理または未保存の変更があります。再確認してください。"), 409
            gate.active += 1
            gate.exclusive = exclusive
            g.maintenance_active = True

    @app.teardown_request
    def leave(error):
        if g.pop("maintenance_active", False):
            with gate.lock:
                gate.active -= 1
                gate.exclusive = False

    @app.after_request
    def observe(response):
        if response.status_code >= 400 and request.path.startswith("/api/"):
            category = request.path.split("/")[2]
            if category == "periods":
                category = "generation"
            record(app.config["APP_CONFIG"].data_dir,
                   category if category in COMPONENTS else "api", response.status_code)
        return response


def history(config):
    if not config.nas_root:
        return []
    folder = config.nas_root / "ShiftPlannerData" / "history"
    try:
        names = sorted((p for p in folder.glob("current-*.zip")
                        if re.fullmatch(r"current-\d{8}-\d{6}-\d{6}\.zip", p.name)), reverse=True)
        return [{"name": p.name, "size": p.stat().st_size,
                 "created_at": datetime.strptime(p.stem[8:], "%Y%m%d-%H%M%S-%f").isoformat(timespec="seconds")}
                for p in names[:50]]
    except (OSError, ValueError):
        return []


@bp.get("/status")
def status():
    config = current_app.config["APP_CONFIG"]
    gate = current_app.extensions["maintenance"]
    info = updates.get_update_status(config.data_dir)
    state = {"awaiting_approval": "ready", "verifying": "downloading",
             "up_to_date": "current", "disabled": "idle"}.get(info["status"], info["status"])
    with gate.lock:
        if gate.approved:
            state = "scheduled"
        if gate.closing:
            state = "applying"
        busy = bool(gate.busy())
    return jsonify(version=APP_VERSION, channel=UPDATE_CHANNEL, busy=busy, history=history(config),
                   update=dict(state=state, version=info.get("version"),
                               error=info.get("error") or info.get("error_code")))


@bp.route("/retention", methods=["GET", "PUT"])
def policy():
    try:
        if request.method == "GET":
            return jsonify(retention.get_retention_settings(request.args.get("scope", "local")))
        return jsonify(retention.put_retention_settings(request.get_json()))
    except (retention.RetentionConflict, FileBusyError) as exc:
        return jsonify(error=str(exc)), 409
    except (ValueError, OSError):
        return jsonify(error="保持設定の値または保存先を確認してください。"), 422


@bp.get("/report")
def report():
    config = current_app.config["APP_CONFIG"]
    events = []
    try:
        with (config.data_dir / "maintenance-events.jsonl").open(encoding="utf-8") as stream:
            for line in deque(stream, maxlen=200):
                stamp, component, code = json.loads(line)
                if type(stamp) is int and component in COMPONENTS and type(code) is int:
                    events.append([stamp, component, code])
    except (ValueError, TypeError, OSError):
        pass
    response = jsonify(version=APP_VERSION, channel=UPDATE_CHANNEL, os=platform.system(),
                       os_version=platform.release(), cpu_count=os.cpu_count(),
                       free_bytes=shutil.disk_usage(config.data_dir).free, events=events)
    response.headers["Cache-Control"] = "no-store"
    return response


def handoff(app, approval):
    data = app.config["APP_CONFIG"].data_dir
    state = updates.verify_staged(data)
    if (state["version"], state["package_sha256"]) != approval:
        raise ValueError("更新内容が変更されました")
    with app.app_context():
        backup = create_backup_zip(reason="before-update", copy_external=False)
        inspect_backup(backup)
    request_file = data / "updates/apply-request.json"
    tmp = request_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(probe=app.config["LAUNCH_PROBE"], version=approval[0],
                                  package_sha256=approval[1],
                                  package_path=str(Path(state["staged_path"]).parent / updates.PACKAGE))),
                   encoding="utf-8")
    tmp.replace(request_file)


def prepare_shutdown(app, reason):
    gate = app.extensions.get("maintenance")
    if not gate:
        return True
    with gate.lock:
        if gate.closing or gate.active:
            return False
        from shift_planner.services.generation_jobs import generation_running
        if generation_running():
            return False
        if (gate.approved and reason == "browser-closed" and not gate.last_close_dirty
                and not gate.tabs and not gate.busy()):
            try:
                handoff(app, gate.approved)
            except Exception:
                record(app.config["APP_CONFIG"].data_dir, "update", 500)
        gate.closing = True
        return True


@bp.post("/update")
def update():
    data = current_app.config["APP_CONFIG"].data_dir
    gate = current_app.extensions["maintenance"]
    body = request.get_json()
    if not isinstance(body, dict) or not current_app.config.get("LAUNCH_PROBE"):
        return jsonify(error="専用ランチャーから起動してください。"), 409
    action = body.get("action")
    with gate.lock:
        if action == "later":
            gate.approved = None
            return jsonify(success=True)
        if action in ("check", "retry") and not gate.approved:
            updates.start_update_check(data, retry=action == "retry")
            return jsonify(success=True)
        state = updates.get_update_status(data)
        if (action not in ("now", "exit") or gate.busy() or body.get("dirty") is not False
                or state["status"] != "awaiting_approval" or body.get("version") != state.get("version")):
            return jsonify(error="処理中、未保存、または更新内容が変わりました。"), 409
        approval = (state["version"], state["package_sha256"])
        if action == "exit":
            gate.last_close_dirty = False
            gate.approved = approval
        else:
            try:
                handoff(current_app._get_current_object(), approval)
            except Exception:
                return jsonify(error="再検証またはバックアップに失敗しました。"), 409
            gate.closing = True
            threading.Timer(1.0, os._exit, args=(0,)).start()
    return jsonify(success=True)
