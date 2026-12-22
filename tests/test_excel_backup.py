from __future__ import annotations

import shutil
from dataclasses import replace
from datetime import date, datetime
from io import BytesIO
from pathlib import Path

import pytest
from flask import Flask
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from sqlalchemy import select

from shift_planner.db import get_session
from shift_planner.domain import (
    AssignmentSource,
    EmploymentType,
    RequestType,
    SolverStatus,
    VersionStatus,
)
from shift_planner.models import (
    Assignment,
    Employee,
    EmployeePartWeeklyDefault,
    ExternalNightLeader,
    ScheduleVersion,
    ShiftRequest,
    ShiftType,
)
from shift_planner.services.backup import (
    create_backup_zip,
    inspect_backup,
    restore_backup_zip,
)
from shift_planner.services.excel import (
    REQUEST_FILL,
    build_schedule_workbook,
    build_master_template,
    build_request_template,
    import_master_workbook,
    import_request_workbook,
)
from shift_planner.services.nas_sync import push_workspace


def test_master_template_has_required_sheets(app: Flask) -> None:
    with app.app_context():
        path = build_master_template()
        workbook = load_workbook(path, read_only=True)
        assert {"職員", "勤務区分", "勤務可否", "パート固定"} <= set(
            workbook.sheetnames
        )


def test_invalid_night_flags_do_not_partially_import(
    app: Flask, simple_period: str
) -> None:
    del simple_period
    with app.app_context():
        session = get_session()
        employee = session.query(Employee).filter_by(code="E01").one()
        original_name = employee.name
        path = build_master_template()
        workbook = load_workbook(path)
        sheet = workbook["職員"]
        target_row = next(
            row
            for row in range(2, sheet.max_row + 1)
            if sheet.cell(row, 1).value == employee.id
        )
        sheet.cell(target_row, 3, "invalid")
        sheet.cell(target_row, 2, "updated-name")
        sheet.cell(target_row, 3, "FULL_TIME")
        sheet.cell(target_row, 11, 0)
        sheet.cell(target_row, 16, True)
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)

        result = import_master_workbook(stream)

        assert result["success"] is False
        assert result["errors"]
        session.expire_all()
        assert session.query(Employee).filter_by(code="E01").one().name == original_name


def test_request_template(app: Flask, simple_period: str) -> None:
    with app.app_context():
        path = build_request_template(simple_period)
        assert path is not None
        workbook = load_workbook(path)
        sheet = workbook["希望"]
        assert path.name.startswith("勤務希望_202607_2026-07-16_2026-08-15")
        assert sheet.cell(1, 1).value == "勤務希望テンプレート"
        assert sheet.cell(1, 2).value == "2026年07月"
        assert sheet.cell(1, 3).value == "対象期間"
        assert sheet.cell(1, 4).value == "2026-07-16～2026-08-15"
        assert sheet.max_column == 33
        assert sheet.max_row == 6
        assert sheet.cell(2, 3).value == datetime(2026, 7, 16)
        assert sheet.cell(2, 3).number_format == "dd"
        assert sheet.cell(2, 19).value == datetime(2026, 8, 1)
        assert sheet.cell(2, 19).number_format == "dd"
        assert sheet.cell(3, 1).value == "曜日"
        assert sheet.cell(3, 2).value == "曜日"
        assert sheet.cell(3, 3).value == "木"
        assert sheet.cell(3, 19).value == "土"
        assert sheet.cell(4, 1).value == "__EXTERNAL_NIGHT_LEADER__"
        assert sheet.cell(4, 2).value == "外部夜勤リーダー"
        assert sheet.freeze_panes == "C4"
        assert sheet.column_dimensions["C"].width == 5


def test_request_template_includes_external_night_leaders(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        session.add(
            ExternalNightLeader(
                period_id=simple_period,
                target_date=date(2026, 7, 17),
                name="外部A",
            )
        )
        session.commit()

        path = build_request_template(simple_period)
        assert path is not None
        workbook = load_workbook(path, read_only=True)
        sheet = workbook["希望"]

        assert sheet.cell(4, 1).value == "__EXTERNAL_NIGHT_LEADER__"
        assert sheet.cell(4, 2).value == "外部夜勤リーダー"
        assert sheet.cell(4, 4).value == "外部A"


def test_request_import_rejects_mismatched_weekday(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        template = build_request_template(simple_period)
        assert template is not None
        workbook = load_workbook(template)
        sheet = workbook["希望"]
        sheet.cell(3, 3).value = "金"
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)

        result = import_request_workbook(simple_period, stream)

        assert result["success"] is False
        assert result["errors"] == [
            "C列の曜日が対象期間と一致しません（期待: 木、入力: 金）"
        ]


def test_request_import_accepts_legacy_template_without_weekday_row(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        template = build_request_template(simple_period)
        assert template is not None
        workbook = load_workbook(template)
        sheet = workbook["希望"]
        sheet.delete_rows(3)
        employee_row = next(
            row
            for row in range(4, sheet.max_row + 1)
            if sheet.cell(row, 2).value != "外部夜勤リーダー"
        )
        employee_id = sheet.cell(employee_row, 1).value
        sheet.cell(employee_row, 3).value = "休"
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)

        result = import_request_workbook(simple_period, stream)

        assert result["success"] is True
        request = session.scalar(
            select(ShiftRequest).where(
                ShiftRequest.period_id == simple_period,
                ShiftRequest.employee_id == employee_id,
                ShiftRequest.target_date == date(2026, 7, 16),
            )
        )
        assert request is not None
        assert request.request_type == RequestType.OFF


def test_request_import_accepts_inactive_employee_requests(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        inactive = session.query(Employee).filter_by(code="E01").one()
        active = session.query(Employee).filter_by(code="E02").one()
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=inactive.id,
                target_date=date(2026, 7, 20),
                request_type=RequestType.OFF,
                source="TEST",
            )
        )
        inactive.active = False
        session.commit()

        template = build_request_template(simple_period)
        assert template is not None
        workbook = load_workbook(template)
        sheet = workbook["希望"]
        assert sheet.max_row == 6
        assert sheet.cell(5, 1).value == inactive.id
        assert sheet.cell(6, 1).value == active.id
        sheet.cell(6, 3).value = "有"
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)

        result = import_request_workbook(simple_period, stream)

        assert result["success"] is True
        rows = session.scalars(
            select(ShiftRequest).where(ShiftRequest.period_id == simple_period)
        ).all()
        assert {
            (item.employee_id, item.target_date, item.request_type)
            for item in rows
        } == {
            (inactive.id, date(2026, 7, 20), RequestType.OFF),
            (active.id, date(2026, 7, 16), RequestType.PAID_LEAVE),
        }


def test_request_template_hides_employees_outside_employment_period(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        retired_before = session.query(Employee).filter_by(code="E01").one()
        mid_retiree = session.query(Employee).filter_by(code="E02").one()
        retired_before.retired_on = date(2026, 7, 15)
        mid_retiree.retired_on = date(2026, 7, 20)
        session.commit()

        template = build_request_template(simple_period)
        assert template is not None
        workbook = load_workbook(template)
        sheet = workbook["希望"]

        employee_ids = [sheet.cell(row, 1).value for row in range(5, sheet.max_row + 1)]
        assert retired_before.id not in employee_ids
        assert mid_retiree.id in employee_ids

        mid_row = employee_ids.index(mid_retiree.id) + 5
        assert sheet.cell(mid_row, 7).value is None
        assert sheet.cell(mid_row, 8).value is None


def test_request_import_rejects_values_outside_employment_period(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.query(Employee).filter_by(code="E01").one()
        employee.retired_on = date(2026, 7, 20)
        session.commit()

        template = build_request_template(simple_period)
        assert template is not None
        workbook = load_workbook(template)
        sheet = workbook["希望"]
        target_row = next(
            row
            for row in range(5, sheet.max_row + 1)
            if sheet.cell(row, 1).value == employee.id
        )
        sheet.cell(target_row, 8).value = "休"
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)

        result = import_request_workbook(simple_period, stream)

        assert result["success"] is False
        assert "在籍期間外" in "\n".join(result["errors"])


def test_request_import_rejects_request_day_shifts_for_wrong_employment_type(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        full_time = session.query(Employee).filter_by(code="E01").one()
        part_time = Employee(
            code="P99",
            name="パート希望日勤取込拒否",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=full_time.primary_floor,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(part_time)
        session.commit()

        template = build_request_template(simple_period)
        assert template is not None
        workbook = load_workbook(template)
        sheet = workbook["希望"]
        full_time_row = next(
            row
            for row in range(5, sheet.max_row + 1)
            if sheet.cell(row, 1).value == full_time.id
        )
        part_time_row = next(
            row
            for row in range(5, sheet.max_row + 1)
            if sheet.cell(row, 1).value == part_time.id
        )
        sheet.cell(full_time_row, 3).value = "☆"
        sheet.cell(part_time_row, 3).value = "○"
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)

        result = import_request_workbook(simple_period, stream)

        assert result["success"] is False
        errors = "\n".join(result["errors"])
        assert "☆を入力できません" in errors
        assert "○を入力できません" in errors


def test_request_import_replaces_external_night_leaders_from_template(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        session.add(
            ExternalNightLeader(
                period_id=simple_period,
                target_date=date(2026, 7, 17),
                name="旧リーダー",
            )
        )
        session.commit()
        template = build_request_template(simple_period)
        assert template is not None
        workbook = load_workbook(template)
        sheet = workbook["希望"]
        sheet.cell(4, 3).value = "新リーダー1"
        sheet.cell(4, 4).value = ""
        sheet.cell(4, 5).value = "新リーダー3"
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)

        result = import_request_workbook(simple_period, stream)

        assert result["success"] is True
        assert result["external_night_leaders"] == 2
        leaders = session.scalars(
            select(ExternalNightLeader)
            .where(ExternalNightLeader.period_id == simple_period)
            .order_by(ExternalNightLeader.target_date)
        ).all()
        assert [(item.target_date, item.name) for item in leaders] == [
            (date(2026, 7, 16), "新リーダー1"),
            (date(2026, 7, 18), "新リーダー3"),
        ]


def test_request_import_without_external_row_preserves_external_night_leaders(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        session.add(
            ExternalNightLeader(
                period_id=simple_period,
                target_date=date(2026, 7, 17),
                name="既存リーダー",
            )
        )
        session.commit()
        template = build_request_template(simple_period)
        assert template is not None
        workbook = load_workbook(template)
        sheet = workbook["希望"]
        sheet.delete_rows(4)
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)

        result = import_request_workbook(simple_period, stream)

        assert result["success"] is True
        leaders = session.scalars(
            select(ExternalNightLeader).where(
                ExternalNightLeader.period_id == simple_period
            )
        ).all()
        assert [(item.target_date, item.name) for item in leaders] == [
            (date(2026, 7, 17), "既存リーダー")
        ]


def test_schedule_workbook_external_leader_dates_and_request_fill(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee_with_request = session.query(Employee).filter_by(code="E01").one()
        part_employee = session.query(Employee).filter_by(code="E02").one()
        part_employee.employment_type = EmploymentType.PART_TIME
        shift = session.query(ShiftType).filter_by(code="3_DAY").one()
        matching_default_date = date(2026, 7, 17)
        changed_default_date = date(2026, 7, 18)
        session.add_all(
            [
                EmployeePartWeeklyDefault(
                    employee_id=part_employee.id,
                    weekday=matching_default_date.weekday(),
                    request_type=RequestType.SHIFT,
                    shift_type_id=shift.id,
                ),
                EmployeePartWeeklyDefault(
                    employee_id=part_employee.id,
                    weekday=changed_default_date.weekday(),
                    request_type=RequestType.SHIFT,
                    shift_type_id=shift.id,
                ),
            ]
        )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee_with_request.id,
                target_date=date(2026, 7, 16),
                request_type=RequestType.SHIFT,
                shift_type_id=shift.id,
                source="TEST",
            )
        )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=part_employee.id,
                target_date=matching_default_date,
                request_type=RequestType.SHIFT,
                shift_type_id=shift.id,
                source="PART_DEFAULT",
            )
        )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=part_employee.id,
                target_date=changed_default_date,
                request_type=RequestType.OFF,
                source="UI",
            )
        )
        session.add(
            ExternalNightLeader(
                period_id=simple_period,
                target_date=matching_default_date,
                name="外部A",
                note="メモ",
            )
        )
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            input_fingerprint="test",
        )
        session.add(version)
        session.flush()
        session.add_all(
            [
                Assignment(
                    version_id=version.id,
                    employee_id=employee_with_request.id,
                    target_date=date(2026, 7, 16),
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                    is_extra_early=True,
                ),
                Assignment(
                    version_id=version.id,
                    employee_id=part_employee.id,
                    target_date=matching_default_date,
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                ),
                Assignment(
                    version_id=version.id,
                    employee_id=part_employee.id,
                    target_date=changed_default_date,
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                ),
            ]
        )
        session.commit()

        path = build_schedule_workbook(version.id)
        assert path is not None
        assert path.name.startswith("勤務表_202607_2026-07-16_2026-08-15_v1")
        workbook = load_workbook(path)
        schedule = workbook["勤務表"]

        assert schedule.cell(1, 1).value == "勤務表"
        assert schedule.cell(1, 2).value == "2026年07月"
        assert schedule.cell(1, 3).value == "対象期間"
        assert schedule.cell(1, 4).value == "2026-07-16～2026-08-15"
        assert schedule.cell(1, 5).value == "版"
        assert schedule.cell(1, 6).value == 1
        header_date = schedule.cell(2, 2).value
        assert header_date.date() == date(2026, 7, 16)
        assert schedule.cell(2, 2).number_format == "m/d"
        assert schedule.cell(3, 1).value == "外部夜勤リーダー"
        assert schedule.cell(3, 3).value == "外部A"
        assert schedule.freeze_panes == "B4"
        assert schedule.column_dimensions["A"].width == 14
        assert schedule.column_dimensions["B"].width == 4
        summary_column = get_column_letter(2 + 31)
        assert schedule.column_dimensions[summary_column].width == 6
        requested_cell = schedule.cell(4, 2)
        part_default_cell = schedule.cell(5, 3)
        part_changed_cell = schedule.cell(5, 4)
        assert requested_cell.value == "バ早"
        assert schedule[f"{summary_column}4"].value == 1
        assert requested_cell.alignment.horizontal == "center"
        assert requested_cell.alignment.vertical == "center"
        assert schedule.cell(3, 3).alignment.horizontal == "center"
        assert requested_cell.fill.fgColor.rgb.endswith(REQUEST_FILL.fgColor.rgb[-6:])
        assert part_default_cell.fill.fgColor.rgb != requested_cell.fill.fgColor.rgb
        assert part_changed_cell.fill.fgColor.rgb.endswith(REQUEST_FILL.fgColor.rgb[-6:])
        assert {"外部応援一覧", "警告一覧", "生成条件"} <= set(workbook.sheetnames)


def test_backup_integrity(app: Flask) -> None:
    with app.app_context():
        path = create_backup_zip(reason="test", copy_external=False)
        manifest = inspect_backup(path)
        assert manifest["format_version"] == 1
        assert manifest["reason"] == "test"


def test_restore_creates_safety_backup(app: Flask, simple_period: str) -> None:
    del simple_period
    with app.app_context():
        session = get_session()
        employee = session.query(Employee).filter_by(code="E01").one()
        employee.name = "backup-name"
        session.commit()
        backup = create_backup_zip(reason="restore-test", copy_external=False)

        employee.name = "changed-name"
        session.commit()
        result = restore_backup_zip(backup)

        restored = get_session().query(Employee).filter_by(code="E01").one()
        assert restored.name == "backup-name"
        assert result["success"] is True
        assert inspect_backup(Path(result["safety_backup"]))["reason"] == "before-restore"


def test_restore_copy_failure_keeps_current_database(
    app: Flask, simple_period: str, monkeypatch
) -> None:
    del simple_period
    from shift_planner.services import backup as backup_service
    from shift_planner.services.file_ops import FileBusyError

    with app.app_context():
        session = get_session()
        employee = session.query(Employee).filter_by(code="E01").one()
        employee.name = "backup-name"
        session.commit()
        backup = create_backup_zip(reason="restore-failure-test", copy_external=False)

        employee.name = "current-name"
        session.commit()

        def fail_copy(*_args, **_kwargs):
            raise FileBusyError("copy blocked")

        monkeypatch.setattr(backup_service, "safe_copy2", fail_copy)
        with pytest.raises(FileBusyError, match="copy blocked"):
            restore_backup_zip(backup)

        current = get_session().query(Employee).filter_by(code="E01").one()
        assert current.name == "current-name"


def test_nas_push_writes_snapshot_without_edit_lock(
    app: Flask, simple_period: str, tmp_path: Path
) -> None:
    del simple_period
    with app.app_context():
        base_config = app.config["APP_CONFIG"]
        nas_root = tmp_path / "nas"
        app.config["APP_CONFIG"] = replace(base_config, nas_root=nas_root)

        employee = get_session().query(Employee).filter_by(code="E01").one()
        employee.name = "local-change"
        get_session().commit()
        pushed = push_workspace()
        assert pushed["success"] is True
        assert (nas_root / "ShiftPlannerData" / "current.zip").exists()
        assert not (nas_root / "ShiftPlannerData" / "edit.lock").exists()


def test_nas_conflict_resolution_accepts_uppercase_choice(
    app: Flask, client, simple_period: str, tmp_path: Path
) -> None:
    del simple_period
    with app.app_context():
        base_config = app.config["APP_CONFIG"]
        nas_root = tmp_path / "nas"
        app.config["APP_CONFIG"] = replace(base_config, nas_root=nas_root)

        employee = get_session().query(Employee).filter_by(code="E01").one()
        employee.name = "remote-change"
        get_session().commit()
        nas_backup = create_backup_zip(reason="remote-change", copy_external=False)
        conflict_dir = nas_root / "ShiftPlannerData" / "conflicts" / "manual"
        conflict_dir.mkdir(parents=True)
        shutil.copy2(nas_backup, conflict_dir / "nas-version.zip")

        employee.name = "local-change"
        get_session().commit()
        local_backup = create_backup_zip(reason="local-change", copy_external=False)
        shutil.copy2(local_backup, conflict_dir / "local-version.zip")

        rejected = client.post(
            "/api/sync/resolve-conflict",
            json={"choice": "invalid", "conflict_dir": str(conflict_dir)},
        )
        assert rejected.status_code == 409
        assert rejected.get_json()["error"] == "choiceはlocalまたはnasです"

        response = client.post(
            "/api/sync/resolve-conflict",
            json={"choice": "NAS", "conflict_dir": str(conflict_dir)},
        )

        assert response.status_code == 200
        assert response.get_json()["selected"] == "nas"
        restored = get_session().query(Employee).filter_by(code="E01").one()
        assert restored.name == "remote-change"
