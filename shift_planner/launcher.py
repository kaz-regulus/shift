from __future__ import annotations

import atexit
import logging
import os
import threading
import time
import webbrowser
from pathlib import Path

from waitress import serve

from shift_planner import create_app
from shift_planner.config import AppConfig
from shift_planner.services.seed import ensure_default_shift_types

logger = logging.getLogger(__name__)


def main() -> None:
    config = AppConfig.load()
    app = create_app(config)
    with app.app_context():
        ensure_default_shift_types()
        if config.nas_root:
            from shift_planner.services.nas_sync import acquire_workspace

            acquire_workspace()
            try:
                from shift_planner.services.updater import schedule_staged_update, stage_update

                update = stage_update()
                if update.get("success") and update.get("update_available"):
                    scheduled = schedule_staged_update(Path(str(update["staged_path"])))
                    if scheduled.get("scheduled"):
                        return
            except Exception as error:
                logger.exception("Automatic update check failed")
                (config.data_dir / "update-error.log").write_text(
                    f"{type(error).__name__}: {error}",
                    encoding="utf-8",
                )

    def shutdown_tasks() -> None:
        with app.app_context():
            try:
                from shift_planner.services.backup import create_backup_zip

                create_backup_zip(reason="application-exit")
                if app.config["APP_CONFIG"].nas_root:
                    from shift_planner.services.nas_sync import push_workspace

                    push_workspace(release_lock=True, reason="application-exit-sync")
            except Exception:
                logger.exception("Shutdown backup or NAS synchronization failed")

    atexit.register(shutdown_tasks)

    url = f"http://{config.host}:{config.port}"

    def open_browser() -> None:
        time.sleep(0.8)
        webbrowser.open(url)

    if os.getenv("SHIFT_PLANNER_NO_BROWSER") != "1":
        threading.Thread(target=open_browser, daemon=True).start()
    serve(app, host=config.host, port=config.port, threads=4)
