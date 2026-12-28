from __future__ import annotations

import json
import sys
from pathlib import Path

from flask import Flask

from shift_planner.config import AppConfig
from shift_planner.db import close_session, initialize_database
from shift_planner.logging_setup import configure_logging

APP_VERSION = "0.1.0"
UPDATE_CHANNEL = "development"
if getattr(sys, "frozen", False):
    info = json.loads((Path(sys._MEIPASS) / "build-info.json").read_text("utf-8"))
    APP_VERSION = info["version"]
    UPDATE_CHANNEL = info["channel"]


def create_app(config: AppConfig | None = None) -> Flask:
    app_config = config or AppConfig.load()
    configure_logging(app_config)
    app = Flask(__name__, instance_path=str(app_config.instance_dir), instance_relative_config=True)
    app.config["APP_CONFIG"] = app_config
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024

    initialize_database(app_config)
    app.teardown_appcontext(close_session)

    from shift_planner.routes.api import api
    from shift_planner.routes.pages import pages
    from shift_planner.routes.maintenance import install_maintenance

    app.register_blueprint(pages)
    app.register_blueprint(api, url_prefix="/api")
    install_maintenance(app)
    with app.app_context():
        from sqlalchemy import func, select

        from shift_planner.db import get_session
        from shift_planner.models import Employee
        from shift_planner.services.employees import (
            normalize_employee_codes,
            normalize_extra_early_max_defaults,
        )
        from shift_planner.services.initial_settings import (
            apply_initial_settings,
            initial_settings_path,
            parse_initial_settings,
        )
        from shift_planner.services.seed import ensure_default_shift_types

        session = get_session()
        if (
            session.scalar(select(func.count(Employee.id))) == 0
            and (path := initial_settings_path()) is not None
        ):
            apply_initial_settings(
                session,
                parse_initial_settings(path),
                backup_reason="before-initial-settings-auto",
            )
        else:
            normalize_employee_codes(session)
        ensure_default_shift_types()
        normalize_extra_early_max_defaults(session)
    return app
