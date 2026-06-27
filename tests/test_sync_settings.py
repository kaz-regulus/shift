from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

from flask import Flask

from shift_planner.db import get_session
from shift_planner.models import SyncState
from shift_planner.services.auto_sync import (
    get_auto_sync_status,
    reset_auto_sync_for_tests,
    schedule_auto_sync,
)
from shift_planner.services import sync_settings


def test_sync_settings_initial_state(client) -> None:
    response = client.get("/api/sync/settings")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["configured"] is False
    assert payload["nas_root"] is None
    assert payload["data_root"] is None


def test_sync_settings_save_updates_file_and_runtime_config(
    app: Flask, client, tmp_path: Path
) -> None:
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()

    response = client.put("/api/sync/settings", json={"nas_root": str(nas_root)})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["configured"] is True
    assert payload["nas_root"] == str(nas_root.resolve())
    assert payload["data_root"] == str(nas_root.resolve() / "ShiftPlannerData")
    assert app.config["APP_CONFIG"].nas_root == nas_root.resolve()
    settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert settings["nas_root"] == str(nas_root.resolve())


def test_sync_settings_rejects_invalid_paths(client, tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    response = client.put("/api/sync/settings", json={"nas_root": str(missing)})
    assert response.status_code == 400

    file_path = tmp_path / "not-a-folder.txt"
    file_path.write_text("x", encoding="utf-8")
    response = client.put("/api/sync/settings", json={"nas_root": str(file_path)})
    assert response.status_code == 400

    data_dir = tmp_path / "nas-root" / "ShiftPlannerData"
    data_dir.mkdir(parents=True)
    response = client.put("/api/sync/settings", json={"nas_root": str(data_dir)})
    assert response.status_code == 400
    assert "親フォルダ" in response.get_json()["error"]


def test_sync_select_folder_uses_dialog_service(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "shift_planner.services.sync_settings.select_nas_root_folder",
        lambda: {"canceled": False, "path": r"\\NAS\share\ShiftPlanner"},
    )

    response = client.post("/api/sync/select-folder")

    assert response.status_code == 200
    assert response.get_json() == {
        "canceled": False,
        "path": r"\\NAS\share\ShiftPlanner",
    }


def test_sync_select_folder_uses_open_dialog_not_folder_browser() -> None:
    source = Path(sync_settings.__file__).read_text(encoding="utf-8")

    assert "IFileOpenDialog" in source
    assert "FOS_PICKFOLDERS" in source
    assert "FolderPicker" in source
    assert "dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7" in source
    assert "d57c7288-d4ad-4768-be02-9d969532d960" not in source
    assert "[IFileOpenDialog](New-Object FileOpenDialog)" not in source
    assert "FolderBrowserDialog" not in source


def test_sync_acquire_uses_saved_nas_root(client, tmp_path: Path) -> None:
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    save_response = client.put("/api/sync/settings", json={"nas_root": str(nas_root)})
    assert save_response.status_code == 200

    acquire_response = client.post("/api/sync/acquire")

    assert acquire_response.status_code == 200
    assert acquire_response.get_json()["success"] is True
    assert (nas_root / "ShiftPlannerData" / "edit.lock").exists()


def test_sync_status_reports_configuration_and_dirty_state(client, tmp_path: Path) -> None:
    response = client.get("/api/sync/status")
    assert response.status_code == 200
    assert response.get_json()["configured"] is False

    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    session = get_session()
    state = session.get(SyncState, 1) or SyncState(id=1)
    session.add(state)
    state.offline_dirty = True
    session.commit()

    response = client.get("/api/sync/status")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["configured"] is True
    assert payload["offline_dirty"] is True
    assert payload["state"] == "idle"


def test_manual_sync_keeps_edit_lock(client, tmp_path: Path) -> None:
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200
    assert client.post("/api/sync/acquire").status_code == 200

    response = client.post("/api/sync/push")

    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert (nas_root / "ShiftPlannerData" / "current.zip").exists()
    assert (nas_root / "ShiftPlannerData" / "edit.lock").exists()


def test_auto_sync_queue_pushes_after_debounce(app: Flask, tmp_path: Path, monkeypatch) -> None:
    reset_auto_sync_for_tests()
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    app.config["APP_CONFIG"] = replace(app.config["APP_CONFIG"], nas_root=nas_root)
    monkeypatch.setattr("shift_planner.services.auto_sync.DEBOUNCE_SECONDS", 0.05)

    with app.app_context():
        schedule_auto_sync(app, reason="test")

    current = nas_root / "ShiftPlannerData" / "current.zip"
    deadline = time.time() + 5
    status = {}
    while time.time() < deadline:
        with app.app_context():
            status = get_auto_sync_status(app)
        if current.exists() and status.get("state") == "idle":
            break
        time.sleep(0.05)

    assert current.exists()
    assert status["state"] == "idle"
    assert status["offline_dirty"] is False
