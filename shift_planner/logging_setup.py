from __future__ import annotations

import logging
from logging.handlers import TimedRotatingFileHandler

from shift_planner.config import AppConfig


def close_configured_logging() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_shift_planner_handler", False):
            root.removeHandler(handler)
            handler.close()


def configure_logging(config: AppConfig) -> None:
    log_dir = config.data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    close_configured_logging()
    handler = TimedRotatingFileHandler(
        log_dir / "shift-planner.log",
        when="midnight",
        backupCount=30,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    handler._shift_planner_handler = True  # type: ignore[attr-defined]
    root.addHandler(handler)
