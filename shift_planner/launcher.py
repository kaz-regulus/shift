from __future__ import annotations

import atexit
import json
import sys
import logging
import os
import threading
import time
import webbrowser


from waitress import serve

from shift_planner import create_app
from shift_planner.config import AppConfig
from shift_planner.routes.maintenance import record
from shift_planner.services import update_manager

logger = logging.getLogger(__name__)


def main() -> None:
    config = AppConfig.load()
    probe = os.environ.pop("SHIFT_UPDATE_PROBE", None)
    if getattr(sys, "frozen", False) and not probe:
        raise RuntimeError("ShiftPlanner.exe から起動してください。")
    try:
        app = create_app(config)
    except Exception:
        record(config.data_dir, "startup", 500)
        raise
    if probe:
        app.config["LAUNCH_PROBE"] = probe
        @app.after_request
        def update_ready(response):
            from flask import request

            if request.path == "/api/health" and response.status_code == 200:
                response.headers["X-Shift-Ready"] = probe
            return response

        def check_updates():
            root = config.data_dir
            try:
                result = root / "updates/apply-result.json"
                if result.is_file():
                    last = json.loads(result.read_bytes())
                    if last["status"] in ("failed", "blocked"):
                        state = update_manager.get_update_status(root)
                        update_manager._save(root / "updates/v2", {
                            **state, "status": "failed", "error_code": "ROLLBACK",
                            "error": "更新できませんでした。復旧状態を確認してください。"
                        })
                        record(root, "update", 500)
                    if last["status"] != "applying":
                        result.unlink(missing_ok=True)
                if update_manager.check_for_updates(root)["status"] == "failed":
                    record(root, "update", 502)
            except Exception:
                record(root, "update", 500)

        threading.Thread(target=check_updates, daemon=True).start()

    def shutdown_tasks() -> None:
        with app.app_context():
            try:
                from shift_planner.services.backup import create_backup_zip

                create_backup_zip(reason="application-exit")
            except Exception:
                logger.exception("Shutdown backup failed")

    atexit.register(shutdown_tasks)

    url = f"http://{config.host}:{config.port}"

    def open_browser() -> None:
        time.sleep(0.8)
        webbrowser.open(url)

    if os.getenv("SHIFT_PLANNER_NO_BROWSER") != "1":
        threading.Thread(target=open_browser, daemon=True).start()
    serve(app, host=config.host, port=config.port, threads=4)
