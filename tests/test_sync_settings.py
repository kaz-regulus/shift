from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

from flask import Flask

from shift_planner.db import get_session
from shift_planner.domain import RuleScope
from shift_planner.models import Employee, ShiftType, StaffingGroupRule, StaffingGroupRuleMember
from shift_planner.services import sync_settings
from shift_planner.services.auto_sync import (
    get_auto_sync_status,
    reset_auto_sync_for_tests,
    schedule_auto_sync,
)
from shift_planner.services.backup import create_backup_zip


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


def test_sync_status_reports_simple_snapshot_state(client, tmp_path: Path) -> None:
    response = client.get("/api/sync/status")
    assert response.status_code == 200
    assert response.get_json()["configured"] is False

    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    response = client.get("/api/sync/status")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["configured"] is True
    assert payload["state"] == "idle"
    assert payload["remote_snapshot_id"] is None
    assert payload["remote_current_updated_at"] is None
    assert payload["local_database_path"]
    assert payload["data_root"] == str(nas_root / "ShiftPlannerData")
    assert payload["remote_changed"] is False
    assert "has_edit_lock" not in payload
    assert "lock" not in payload


def test_sync_push_creates_current_zip_and_history(
    client, tmp_path: Path, simple_period: str
) -> None:
    del simple_period
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    first = client.post("/api/sync/push", json={"force": False})
    assert first.status_code == 200
    current = nas_root / "ShiftPlannerData" / "current.zip"
    assert current.exists()
    assert not (nas_root / "ShiftPlannerData" / "edit.lock").exists()

    session = get_session()
    employee = session.query(Employee).filter_by(code="E01").one()
    employee.name = "changed-for-second-push"
    session.commit()

    second = client.post("/api/sync/push", json={"force": False})
    assert second.status_code == 200
    history = list((nas_root / "ShiftPlannerData" / "history").glob("current-*.zip"))
    assert len(history) == 1


def test_sync_pull_restores_current_zip(client, tmp_path: Path, simple_period: str) -> None:
    del simple_period
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    session = get_session()
    employee = session.query(Employee).filter_by(code="E01").one()
    employee.name = "remote-name"
    session.commit()
    assert client.post("/api/sync/push", json={"force": False}).status_code == 200

    employee = session.query(Employee).filter_by(code="E01").one()
    employee.name = "local-name"
    session.commit()

    response = client.post("/api/sync/pull")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["snapshot_id"]
    assert payload["database_sha256"] == payload["manifest"]["database_sha256"]
    assert payload["local_database_path"]
    assert payload["safety_backup"]
    restored = get_session().query(Employee).filter_by(code="E01").one()
    assert restored.name == "remote-name"


def test_sync_pull_restores_employee_night_settings(
    client, tmp_path: Path, simple_period: str
) -> None:
    del simple_period
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    session = get_session()
    employee = session.query(Employee).filter_by(code="E01").one()
    employee.can_work_night = True
    employee.can_be_night_leader = True
    employee.can_after_night_work = True
    employee.night_min = 1
    employee.night_target = 2
    employee.night_max = 3
    employee.can_auto_half_day = False
    employee.default_paid_leave_target_units = 4
    session.commit()
    assert client.post("/api/sync/push", json={"force": False}).status_code == 200

    employee = session.query(Employee).filter_by(code="E01").one()
    employee.can_work_night = False
    employee.can_be_night_leader = False
    employee.can_after_night_work = False
    employee.night_min = 0
    employee.night_target = 0
    employee.night_max = 0
    employee.can_auto_half_day = True
    employee.default_paid_leave_target_units = 0
    session.commit()

    response = client.post("/api/sync/pull")

    assert response.status_code == 200
    restored = get_session().query(Employee).filter_by(code="E01").one()
    assert restored.can_work_night is True
    assert restored.can_be_night_leader is True
    assert restored.can_after_night_work is True
    assert restored.night_min == 1
    assert restored.night_target == 2
    assert restored.night_max == 3
    assert restored.can_auto_half_day is False
    assert restored.default_paid_leave_target_units == 4


def test_sync_pull_restores_shift_type_active_state(
    client, tmp_path: Path, simple_period: str
) -> None:
    del simple_period
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    session = get_session()
    shift = session.query(ShiftType).filter_by(code="3_DAY").one()
    shift_id = shift.id
    shift.active = True
    session.commit()
    assert client.post("/api/sync/push", json={"force": False}).status_code == 200

    shift = session.query(ShiftType).filter_by(id=shift_id).one()
    shift.active = False
    session.commit()

    response = client.post("/api/sync/pull")

    assert response.status_code == 200
    restored = get_session().query(ShiftType).filter_by(id=shift_id).one()
    assert restored.active is True


def test_sync_pull_restores_staffing_group_rules(
    client, tmp_path: Path, simple_period: str
) -> None:
    del simple_period
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    session = get_session()
    shift = session.query(ShiftType).filter_by(code="3_DAY").one()
    shift_id = shift.id
    rule = StaffingGroupRule(
        name="remote-staffing-group",
        scope=RuleScope.WEEKDAY,
        weekday=0,
        target_date=None,
        min_count=2,
        active=True,
    )
    session.add(rule)
    session.flush()
    rule_id = rule.id
    session.add(StaffingGroupRuleMember(group_rule_id=rule_id, shift_type_id=shift_id))
    session.commit()
    assert client.post("/api/sync/push", json={"force": False}).status_code == 200

    rule = session.query(StaffingGroupRule).filter_by(id=rule_id).one()
    rule.min_count = 1
    rule.active = False
    rule.members.clear()
    session.commit()

    response = client.post("/api/sync/pull")

    assert response.status_code == 200
    restored = get_session().query(StaffingGroupRule).filter_by(id=rule_id).one()
    assert restored.name == "remote-staffing-group"
    assert restored.scope == RuleScope.WEEKDAY
    assert restored.weekday == 0
    assert restored.min_count == 2
    assert restored.active is True
    assert [member.shift_type_id for member in restored.members] == [shift_id]


def test_sync_pull_replaces_stale_sqlite_sidecars(
    app: Flask, client, tmp_path: Path, simple_period: str
) -> None:
    del simple_period
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    session = get_session()
    employee = session.query(Employee).filter_by(code="E01").one()
    employee.name = "remote-name"
    session.commit()
    assert client.post("/api/sync/push", json={"force": False}).status_code == 200

    employee = session.query(Employee).filter_by(code="E01").one()
    employee.name = "local-name"
    session.commit()
    database_path = app.config["APP_CONFIG"].database_path
    stale_sidecars = [Path(f"{database_path}-wal"), Path(f"{database_path}-shm")]
    stale_before = {path: path.read_bytes() for path in stale_sidecars if path.exists()}

    response = client.post("/api/sync/pull")

    assert response.status_code == 200
    restored = get_session().query(Employee).filter_by(code="E01").one()
    assert restored.name == "remote-name"
    for path, previous_bytes in stale_before.items():
        assert not path.exists() or path.read_bytes() != previous_bytes


def test_sync_push_requires_force_when_remote_changed(
    app: Flask, client, tmp_path: Path, simple_period: str
) -> None:
    del simple_period
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200
    assert client.post("/api/sync/push", json={"force": False}).status_code == 200

    with app.app_context():
        session = get_session()
        employee = session.query(Employee).filter_by(code="E01").one()
        employee.name = "remote-change"
        session.commit()
        remote_backup = create_backup_zip(reason="remote-change", copy_external=False)
    current = nas_root / "ShiftPlannerData" / "current.zip"
    shutil.copy2(remote_backup, current)

    session = get_session()
    employee = session.query(Employee).filter_by(code="E01").one()
    employee.name = "local-change"
    session.commit()

    rejected = client.post("/api/sync/push", json={"force": False})
    assert rejected.status_code == 409
    payload = rejected.get_json()
    assert payload["remote_changed"] is True

    forced = client.post("/api/sync/push", json={"force": True})
    assert forced.status_code == 200
    assert forced.get_json()["success"] is True


def test_normal_write_does_not_auto_publish_to_nas(
    client, tmp_path: Path, simple_period: str
) -> None:
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    response = client.put(f"/api/periods/{simple_period}/requests", json=[])

    assert response.status_code == 200
    assert not (nas_root / "ShiftPlannerData" / "current.zip").exists()
    assert not (nas_root / "ShiftPlannerData" / "edit.lock").exists()


def test_auto_sync_queue_is_noop_after_simplification(app: Flask, tmp_path: Path) -> None:
    reset_auto_sync_for_tests()
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    app.config["APP_CONFIG"] = replace(app.config["APP_CONFIG"], nas_root=nas_root)

    with app.app_context():
        schedule_auto_sync(app, reason="test")
        status = get_auto_sync_status(app)

    assert status["state"] == "idle"
    assert not (nas_root / "ShiftPlannerData" / "current.zip").exists()


def test_sync_acquire_is_compatibility_noop(client, tmp_path: Path) -> None:
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(nas_root)}).status_code == 200

    response = client.post("/api/sync/acquire")

    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert not (nas_root / "ShiftPlannerData" / "edit.lock").exists()
