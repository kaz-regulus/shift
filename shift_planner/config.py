from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from platformdirs import user_data_dir


@dataclass(frozen=True, slots=True)
class AppConfig:
    data_dir: Path
    instance_dir: Path
    database_path: Path
    backup_dir: Path
    sync_work_dir: Path
    nas_root: Path | None
    initial_settings_path: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8765
    solver_time_limit_seconds: int = 300
    solver_worker_count: int = 0
    diagnostic_time_limit_seconds: int = 300
    secret_key: str = "local-only"

    @classmethod
    def load(cls) -> AppConfig:
        configured_root = os.getenv("SHIFT_PLANNER_DATA_DIR")
        root = Path(configured_root) if configured_root else Path(user_data_dir("ShiftPlanner"))
        root = root.expanduser().resolve()
        instance_dir = root / "instance"
        settings_path = root / "settings.json"
        settings: dict[str, object] = {}
        if settings_path.exists():
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        nas_value = os.getenv("SHIFT_PLANNER_NAS_ROOT") or settings.get("nas_root")
        nas_root = Path(str(nas_value)).expanduser().absolute() if nas_value else None
        initial_settings_value = (
            os.getenv("SHIFT_PLANNER_INITIAL_SETTINGS_XLSX")
            or settings.get("initial_settings_path")
        )
        if initial_settings_value:
            initial_settings_path = Path(str(initial_settings_value)).expanduser().resolve()
        else:
            bundled_initial_settings = (
                Path(getattr(sys, "_MEIPASS", Path.cwd()))
                / "initial-settings"
                / "設定バックアップ.xlsx"
            )
            local_initial_settings = Path.cwd() / "initial-settings" / "設定バックアップ.xlsx"
            initial_settings_path = (
                bundled_initial_settings
                if bundled_initial_settings.exists()
                else local_initial_settings
                if local_initial_settings.exists()
                else root / "initial-settings" / "設定バックアップ.xlsx"
            )
        return cls(
            data_dir=root,
            instance_dir=instance_dir,
            database_path=instance_dir / "shift_planner.db",
            backup_dir=root / "backups",
            sync_work_dir=root / "sync-work",
            nas_root=nas_root,
            initial_settings_path=initial_settings_path,
            host=str(settings.get("host", "127.0.0.1")),
            port=int(settings.get("port", 8765)),
            solver_time_limit_seconds=int(settings.get("solver_time_limit_seconds", 300)),
            solver_worker_count=int(
                os.getenv("SHIFT_PLANNER_SOLVER_WORKERS")
                or settings.get("solver_worker_count", 0)
            ),
            diagnostic_time_limit_seconds=int(
                settings.get("diagnostic_time_limit_seconds", 300)
            ),
        )

    def ensure_directories(self) -> None:
        for path in (self.data_dir, self.instance_dir, self.backup_dir, self.sync_work_dir):
            path.mkdir(parents=True, exist_ok=True)
