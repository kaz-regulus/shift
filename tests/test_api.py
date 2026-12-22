from __future__ import annotations


def test_delete_period_requires_month_confirmation_and_creates_backup(
    app, client, simple_period: str, tmp_path
) -> None:
    import sqlite3
    import zipfile
    from datetime import date

    from sqlalchemy import func, select

    from shift_planner.db import get_session
    from shift_planner.domain import (
        AssignmentSource,
        RequestType,
        SolverStatus,
        VersionStatus,
    )
    from shift_planner.models import (
        Assignment,
        Employee,
        ExternalNightLeader,
        PeriodEmployeeSetting,
        ScheduleVersion,
        ScheduleWarning,
        ShiftRequest,
        ShiftType,
    )
    from shift_planner.services.backup import inspect_backup

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert shift is not None
        request_row = ShiftRequest(
            period_id=simple_period,
            employee_id=employee.id,
            target_date=date(2026, 7, 20),
            request_type=RequestType.OFF,
            source="TEST",
        )
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.FINAL,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="delete-test",
        )
        session.add_all(
            [
                request_row,
                version,
                ExternalNightLeader(
                    period_id=simple_period,
                    target_date=date(2026, 7, 21),
                    name="外部",
                ),
            ]
        )
        session.flush()
        assignment = Assignment(
            version_id=version.id,
            employee_id=employee.id,
            target_date=date(2026, 7, 16),
            shift_type_id=shift.id,
            symbol_snapshot=shift.symbol,
            source=AssignmentSource.GENERATED,
        )
        warning = ScheduleWarning(
            version_id=version.id,
            code="DELETE_TEST",
            message="削除連鎖確認",
        )
        session.add_all([assignment, warning])
        session.commit()
        version_id = version.id

    rejected = client.delete(
        f"/api/periods/{simple_period}",
        json={"confirmation": "2026-08"},
    )
    assert rejected.status_code == 400
    assert client.get(f"/api/periods/{simple_period}").status_code == 200
    assert list(app.config["APP_CONFIG"].backup_dir.glob("*.zip")) == []

    deleted = client.delete(
        f"/api/periods/{simple_period}",
        json={"confirmation": "2026-07"},
    )
    assert deleted.status_code == 200
    payload = deleted.get_json()
    assert payload["deleted_id"] == simple_period
    assert payload["summary"] == {
        "requests": 1,
        "versions": 1,
        "final_versions": 1,
    }
    backup_path = app.config["APP_CONFIG"].backup_dir / payload["backup_name"]
    assert backup_path.exists()
    manifest = inspect_backup(backup_path)
    assert manifest["reason"] == f"before-period-delete:{simple_period}"

    extracted = tmp_path / "before-period-delete.db"
    with zipfile.ZipFile(backup_path) as archive:
        extracted.write_bytes(archive.read("shift_planner.db"))
    connection = sqlite3.connect(extracted)
    try:
        count = connection.execute(
            "SELECT COUNT(*) FROM schedule_periods WHERE id = ?",
            (simple_period,),
        ).fetchone()
        assert count == (1,)
    finally:
        connection.close()
    assert client.get(f"/api/periods/{simple_period}").status_code == 404
    assert (
        client.delete(
            f"/api/periods/{simple_period}",
            json={"confirmation": "2026-07"},
        ).status_code
        == 404
    )
    with app.app_context():
        session = get_session()
        assert session.scalar(
            select(func.count(ShiftRequest.id)).where(
                ShiftRequest.period_id == simple_period
            )
        ) == 0
        assert session.scalar(
            select(func.count(PeriodEmployeeSetting.employee_id)).where(
                PeriodEmployeeSetting.period_id == simple_period
            )
        ) == 0
        assert session.scalar(
            select(func.count(ExternalNightLeader.id)).where(
                ExternalNightLeader.period_id == simple_period
            )
        ) == 0
        assert session.get(ScheduleVersion, version_id) is None
        assert session.get(Assignment, assignment.id) is None
        assert session.get(ScheduleWarning, warning.id) is None


def test_diagnose_reports_staffing_group_candidate_shortage(app, client, simple_period: str) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import RuleScope
    from shift_planner.models import (
        ShiftType,
        StaffingGroupRule,
        StaffingGroupRuleMember,
    )

    with app.app_context():
        session = get_session()
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert shift is not None
        group = StaffingGroupRule(
            name="候補不足グループ",
            scope=RuleScope.DATE,
            target_date=date(2026, 7, 20),
            min_count=99,
            active=True,
        )
        group.members = [StaffingGroupRuleMember(shift_type_id=shift.id)]
        session.add(group)
        session.commit()
        group_id = group.id

    response = client.post(f"/api/periods/{simple_period}/diagnose")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "DIAGNOSED"
    assert payload["diagnostic_issues"]
    issue = next(
        item
        for item in payload["diagnostic_issues"]
        if item["code"] == "STAFFING_GROUP_CANDIDATE_SHORTAGE"
    )
    assert issue["group_name"] == "候補不足グループ"
    assert issue["required_count"] == 99
    assert issue["candidate_count"] < issue["required_count"]
    assert any(
        item["type"] == "STAFFING_GROUP" and item["rule_id"] == group_id
        for item in payload["checked_constraints"]
    )
    assert any(item["code"] == "RELAX_STAFFING_GROUP" for item in payload["recommendations"])

    with app.app_context():
        session = get_session()
        unchanged = session.get(StaffingGroupRule, group_id)
        assert unchanged is not None
        assert unchanged.active is True
        assert unchanged.min_count == 99


def test_generate_accepts_single_day_staffing_group_relaxation(
    app, client, simple_period: str, monkeypatch
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import RuleScope, SolverStatus
    from shift_planner.models import (
        ShiftType,
        StaffingGroupRule,
        StaffingGroupRuleMember,
    )

    with app.app_context():
        session = get_session()
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert shift is not None
        group = StaffingGroupRule(
            name="通常生成緩和グループ",
            scope=RuleScope.WEEKDAY,
            weekday=3,
            min_count=2,
            active=True,
        )
        group.members = [StaffingGroupRuleMember(shift_type_id=shift.id)]
        session.add(group)
        session.commit()
        group_id = group.id

    captured: dict[str, object] = {}

    def fake_generate_schedule(period_id: str, **kwargs):
        captured["period_id"] = period_id
        captured["staffing_group_relaxations"] = kwargs.get("staffing_group_relaxations")
        captured["relaxations"] = kwargs.get("relaxations")
        return {
            "status": SolverStatus.SUCCESS.value,
            "version": {"id": "generated-version"},
            "message": "生成しました",
        }

    monkeypatch.setattr(
        "shift_planner.services.solver.generate_schedule",
        fake_generate_schedule,
    )

    response = client.post(
        f"/api/periods/{simple_period}/generate",
        json={
            "staffing_group_relaxations": [
                {
                    "rule_id": group_id,
                    "target_date": "2026-07-16",
                    "min_count": 1,
                }
            ]
        },
    )

    assert response.status_code == 201
    payload = response.get_json()
    assert payload["staffing_group_relaxations"] == [
        {
            "type": "staffing_group_relaxation",
            "rule_id": group_id,
            "group_name": "通常生成緩和グループ",
            "target_date": "2026-07-16",
            "original_min_count": 2,
            "min_count": 1,
            "member_shifts": [shift.symbol],
        }
    ]
    assert captured["staffing_group_relaxations"] == {
        (group_id, date(2026, 7, 16)): 1
    }
    assert captured["relaxations"] == payload["staffing_group_relaxations"]

    with app.app_context():
        session = get_session()
        unchanged = session.get(StaffingGroupRule, group_id)
        assert unchanged is not None
        assert unchanged.min_count == 2


def test_generate_rejects_invalid_staffing_group_relaxation(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import RuleScope
    from shift_planner.models import (
        ShiftType,
        StaffingGroupRule,
        StaffingGroupRuleMember,
    )

    with app.app_context():
        session = get_session()
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert shift is not None
        group = StaffingGroupRule(
            name="不正緩和グループ",
            scope=RuleScope.DATE,
            target_date=date(2026, 7, 16),
            min_count=2,
            active=True,
        )
        group.members = [StaffingGroupRuleMember(shift_type_id=shift.id)]
        session.add(group)
        session.commit()
        group_id = group.id

    response = client.post(
        f"/api/periods/{simple_period}/generate",
        json={
            "staffing_group_relaxations": [
                {
                    "rule_id": group_id,
                    "target_date": "2026-07-16",
                    "min_count": 2,
                }
            ]
        },
    )

    assert response.status_code == 422
    assert response.get_json()["error"] == "勤務グループ緩和は現在の下限人数より小さい値にしてください。"


def test_delete_period_aborts_when_backup_fails(
    client, simple_period: str, monkeypatch
) -> None:
    def fail_backup(**_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(
        "shift_planner.services.backup.create_backup_zip",
        fail_backup,
    )
    response = client.delete(
        f"/api/periods/{simple_period}",
        json={"confirmation": "2026-07"},
    )
    assert response.status_code == 422
    assert "バックアップ" in response.get_json()["error"]
    assert client.get(f"/api/periods/{simple_period}").status_code == 200


def test_delete_draft_version_creates_backup_and_removes_children(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, SolverStatus, VersionStatus
    from shift_planner.models import (
        Assignment,
        Employee,
        ScheduleVersion,
        ScheduleWarning,
        ShiftType,
    )
    from shift_planner.services.backup import inspect_backup

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert shift is not None
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="delete-version-test",
        )
        session.add(version)
        session.flush()
        assignment = Assignment(
            version_id=version.id,
            employee_id=employee.id,
            target_date=date(2026, 7, 16),
            shift_type_id=shift.id,
            symbol_snapshot=shift.symbol,
            source=AssignmentSource.GENERATED,
        )
        warning = ScheduleWarning(
            version_id=version.id,
            code="DELETE_VERSION_TEST",
            message="delete-version-test",
        )
        session.add_all([assignment, warning])
        session.commit()
        version_id = version.id
        assignment_id = assignment.id
        warning_id = warning.id

    response = client.delete(f"/api/versions/{version_id}")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["deleted_id"] == version_id
    backup_path = app.config["APP_CONFIG"].backup_dir / payload["backup_name"]
    assert backup_path.exists()
    manifest = inspect_backup(backup_path)
    assert manifest["reason"] == f"before-version-delete:{version_id}"
    with app.app_context():
        session = get_session()
        assert session.get(ScheduleVersion, version_id) is None
        assert session.get(Assignment, assignment_id) is None
        assert session.get(ScheduleWarning, warning_id) is None


def test_delete_final_version_is_rejected(app, client, simple_period: str) -> None:
    from shift_planner.db import get_session
    from shift_planner.domain import SolverStatus, VersionStatus
    from shift_planner.models import ScheduleVersion

    with app.app_context():
        session = get_session()
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.FINAL,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="delete-final-version-test",
        )
        session.add(version)
        session.commit()
        version_id = version.id

    response = client.delete(f"/api/versions/{version_id}")

    assert response.status_code == 422
    with app.app_context():
        assert get_session().get(ScheduleVersion, version_id) is not None
    assert list(app.config["APP_CONFIG"].backup_dir.glob("*.zip")) == []


def test_record_absence_creates_missing_system_absence_shift(
    app, client, simple_period: str, monkeypatch
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, ShiftCategory, SolverStatus, VersionStatus
    from shift_planner.models import Assignment, Employee, ScheduleVersion, ShiftType

    generated_fixed: dict[tuple[str, object], str] = {}

    def fake_generate_schedule(period_id, *, fixed_assignments=None, reason="生成", **kwargs):
        nonlocal generated_fixed
        del kwargs
        session = get_session()
        generated_fixed = dict(fixed_assignments or {})
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert absence_shift is not None
        version = ScheduleVersion(
            period_id=period_id,
            version_number=2,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-test",
            reason=reason,
        )
        session.add(version)
        session.flush()
        employee_id, target_date = next(iter(generated_fixed.keys()))
        session.add(
            Assignment(
                version_id=version.id,
                employee_id=employee_id,
                target_date=target_date,
                shift_type_id=absence_shift.id,
                symbol_snapshot=absence_shift.symbol,
                source=AssignmentSource.GENERATED,
            )
        )
        session.commit()
        return {"version": version.to_dict()}

    monkeypatch.setattr("shift_planner.services.versions.generate_schedule", fake_generate_schedule)

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        absence = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert employee is not None
        assert shift is not None
        assert absence is not None
        session.delete(absence)
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-source",
        )
        session.add(version)
        session.flush()
        session.add(
            Assignment(
                version_id=version.id,
                employee_id=employee.id,
                target_date=date(2026, 7, 16),
                shift_type_id=shift.id,
                symbol_snapshot=shift.symbol,
                source=AssignmentSource.GENERATED,
            )
        )
        session.commit()
        version_id = version.id
        employee_id = employee.id
        original_shift_id = shift.id

    response = client.post(
        f"/api/versions/{version_id}/absence",
        json={
            "employee_id": employee_id,
            "target_date": "2026-07-16",
            "note": "test absence",
        },
    )

    assert response.status_code == 201
    with app.app_context():
        session = get_session()
        absence = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert absence is not None
        assert absence.category == ShiftCategory.ABSENCE
        assert absence.counts_as_work_day is False
        assert absence.counts_toward_staffing is False
        assert generated_fixed[(employee_id, date(2026, 7, 16))] == absence.id
        new_version_id = response.get_json()["version"]["id"]
        absence_row = session.scalar(
            select(Assignment).where(
                Assignment.version_id == new_version_id,
                Assignment.employee_id == employee_id,
                Assignment.target_date == date(2026, 7, 16),
            )
        )
        assert absence_row is not None
        assert absence_row.shift_type_id == absence.id
        assert absence_row.symbol_snapshot == "欠"
        assert absence_row.source == AssignmentSource.ABSENCE
        assert absence_row.original_shift_type_id == original_shift_id
        assert "note" not in absence_row.metadata_json
        assert absence_row.metadata_json["absence_range"] == {
            "start_date": "2026-07-16",
            "end_date": "2026-07-16",
        }
        assert absence_row.metadata_json["absence_window"] == {
            "label": "最小範囲 / 直接候補",
            "start_date": "2026-07-16",
            "end_date": "2026-07-16",
        }
        assert absence_row.metadata_json["candidate_stage"] == "最小範囲 / 直接候補"
        assert response.get_json()["absence_range"] == {
            "start_date": "2026-07-16",
            "end_date": "2026-07-16",
        }
        assert response.get_json()["absence_window"] == {
            "label": "最小範囲 / 直接候補",
            "start_date": "2026-07-16",
            "end_date": "2026-07-16",
        }


def test_validator_allows_fixed_absence_assignment(app, simple_period: str) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.models import Employee, ShiftType
    from shift_planner.services.scheduling_context import load_context
    from shift_planner.services.validator import validate_assignment_map

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert employee is not None
        assert day_shift is not None
        assert absence_shift is not None
        assignments = {
            (employee.id, target_date): day_shift.id
            for target_date in (date(2026, 7, 16),)
        }
        assignments[(employee.id, date(2026, 7, 16))] = absence_shift.id
        context = load_context(
            session,
            simple_period,
            fixed_assignments={(employee.id, date(2026, 7, 16)): absence_shift.id},
        )

        errors, _warnings = validate_assignment_map(context, assignments)

    assert not [
        message for message in errors if "禁止または所属外の勤務" in message
    ]


def test_record_absence_expands_regeneration_window(
    app, client, simple_period: str, monkeypatch
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, SolverStatus, VersionStatus
    from shift_planner.models import Assignment, Employee, ScheduleVersion, ShiftType

    fixed_counts: list[int] = []

    def fake_generate_schedule(period_id, *, fixed_assignments=None, reason="生成", **kwargs):
        del kwargs, reason
        session = get_session()
        fixed = dict(fixed_assignments or {})
        fixed_counts.append(len(fixed))
        if len(fixed) > 1000:
            return {
                "status": "INFEASIBLE",
                "message": f"fixed={len(fixed)}",
                "elapsed_seconds": 0,
            }
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert absence_shift is not None
        employee_id, target_date = next(iter(fixed.keys()))
        version = ScheduleVersion(
            period_id=period_id,
            version_number=10 + len(fixed_counts),
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-window-test",
        )
        session.add(version)
        session.flush()
        session.add(
            Assignment(
                version_id=version.id,
                employee_id=employee_id,
                target_date=target_date,
                shift_type_id=absence_shift.id,
                symbol_snapshot=absence_shift.symbol,
                source=AssignmentSource.GENERATED,
            )
        )
        session.commit()
        return {
            "version": version.to_dict(),
            "status": "SUCCESS",
            "message": "ok",
        }

    monkeypatch.setattr("shift_planner.services.versions.generate_schedule", fake_generate_schedule)

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert shift is not None
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-window-source",
        )
        session.add(version)
        session.flush()
        for target_date in (date(2026, 7, 16), date(2026, 7, 17), date(2026, 7, 18)):
            session.add(
                Assignment(
                    version_id=version.id,
                    employee_id=employee.id,
                    target_date=target_date,
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                )
            )
        session.commit()
        version_id = version.id
        employee_id = employee.id

    response = client.post(
        f"/api/versions/{version_id}/absence",
        json={
            "employee_id": employee_id,
            "target_date": "2026-07-16",
            "note": "wide window",
        },
    )

    assert response.status_code == 201
    payload = response.get_json()
    assert fixed_counts == [3]
    assert payload["absence_window"] == {
        "label": "最小範囲 / 直接候補",
        "start_date": "2026-07-16",
        "end_date": "2026-07-16",
    }
    assert [attempt["label"] for attempt in payload["absence_attempts"]] == [
        "最小範囲 / 直接候補",
    ]
    with app.app_context():
        session = get_session()
        absence_row = session.scalar(
            select(Assignment).where(
                Assignment.version_id == payload["version"]["id"],
                Assignment.employee_id == employee_id,
                Assignment.target_date == date(2026, 7, 16),
            )
        )
        assert absence_row is not None
        assert "note" not in absence_row.metadata_json
        assert absence_row.metadata_json["absence_window"]["label"] == "最小範囲 / 直接候補"


def test_record_absence_range_keeps_outside_range_fixed_and_opens_candidates(
    app, client, simple_period: str, monkeypatch
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, SolverStatus, VersionStatus
    from shift_planner.models import Assignment, Employee, PeriodEmployeeSetting, ScheduleVersion, ShiftType

    captured_fixed: dict[tuple[str, date], str] = {}
    captured_preferred: dict[tuple[str, date], str] = {}
    captured_manual_fixed: set[tuple[str, date]] = set()
    captured_holiday_overrides: dict[str, int] = {}
    captured_relaxations: list[dict[str, object]] = []

    def fake_generate_schedule(
        period_id,
        *,
        fixed_assignments=None,
        manual_fixed_assignments=None,
        preferred_assignments=None,
        holiday_target_overrides=None,
        relaxations=None,
        reason="生成",
        **kwargs,
    ):
        del kwargs, reason
        nonlocal captured_fixed, captured_preferred, captured_manual_fixed, captured_holiday_overrides
        nonlocal captured_relaxations
        session = get_session()
        captured_fixed = dict(fixed_assignments or {})
        captured_manual_fixed = set(manual_fixed_assignments or set())
        captured_preferred = dict(preferred_assignments or {})
        captured_holiday_overrides = dict(holiday_target_overrides or {})
        captured_relaxations = list(relaxations or [])
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert absence_shift is not None
        assert day_shift is not None
        employees = session.scalars(select(Employee).order_by(Employee.code)).all()
        employee_a = next(item for item in employees if item.code == "E01")
        employee_b = next(item for item in employees if item.code == "E02")
        version = ScheduleVersion(
            period_id=period_id,
            version_number=11,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=captured_relaxations,
            input_fingerprint="absence-range-test",
        )
        session.add(version)
        session.flush()
        for employee, target_date, shift in (
            (employee_a, date(2026, 7, 16), absence_shift),
            (employee_a, date(2026, 7, 17), absence_shift),
            (employee_a, date(2026, 7, 18), day_shift),
            (employee_b, date(2026, 7, 16), day_shift),
            (employee_b, date(2026, 7, 17), day_shift),
            (employee_b, date(2026, 7, 18), day_shift),
        ):
            session.add(
                Assignment(
                    version_id=version.id,
                    employee_id=employee.id,
                    target_date=target_date,
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                )
            )
        session.commit()
        return {"version": version.to_dict(), "status": "SUCCESS", "message": "ok"}

    monkeypatch.setattr("shift_planner.services.versions.generate_schedule", fake_generate_schedule)

    with app.app_context():
        session = get_session()
        employee_a = session.scalar(select(Employee).where(Employee.code == "E01"))
        employee_b = session.scalar(select(Employee).where(Employee.code == "E02"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        if rest_shift is None:
            rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "SHIFT_REST"))
        assert employee_a is not None
        assert employee_b is not None
        assert shift is not None
        assert rest_shift is not None
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-range-source",
        )
        session.add(version)
        session.flush()
        for target_date in (date(2026, 7, 16), date(2026, 7, 17), date(2026, 7, 18)):
            for employee in (employee_a, employee_b):
                source_shift = (
                    rest_shift
                    if employee.id == employee_a.id and target_date == date(2026, 7, 17)
                    else shift
                )
                session.add(
                    Assignment(
                        version_id=version.id,
                        employee_id=employee.id,
                        target_date=target_date,
                        shift_type_id=source_shift.id,
                        symbol_snapshot=source_shift.symbol,
                        source=AssignmentSource.GENERATED,
                    )
                )
        session.commit()
        version_id = version.id
        absent_employee_id = employee_a.id
        candidate_employee_id = employee_b.id
        original_holiday_target = session.scalar(
            select(PeriodEmployeeSetting.holiday_target_units).where(
                PeriodEmployeeSetting.period_id == simple_period,
                PeriodEmployeeSetting.employee_id == employee_a.id,
            )
        )
        assert original_holiday_target == 30

    response = client.post(
        f"/api/versions/{version_id}/absence",
        json={
            "employee_id": absent_employee_id,
            "start_date": "2026-07-16",
            "end_date": "2026-07-17",
        },
    )

    assert response.status_code == 201
    payload = response.get_json()
    assert payload["absence_range"] == {
        "start_date": "2026-07-16",
        "end_date": "2026-07-17",
    }
    assert payload["absence_candidate_stage"] == "最小範囲 / 直接候補"
    assert payload["changed_employee_count"] == 1
    assert payload["changed_cell_count"] == 2
    assert captured_holiday_overrides == {absent_employee_id: 28}
    assert captured_manual_fixed == set()
    assert captured_relaxations == [
        {
            "type": "absence_holiday_target_override",
            "employee_id": absent_employee_id,
            "deducted_units": 2,
            "original_target_units": 30,
            "adjusted_target_units": 28,
        }
    ]
    with app.app_context():
        session = get_session()
        absence = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert absence is not None
        unchanged_target = session.scalar(
            select(PeriodEmployeeSetting.holiday_target_units).where(
                PeriodEmployeeSetting.period_id == simple_period,
                PeriodEmployeeSetting.employee_id == absent_employee_id,
            )
        )
        assert unchanged_target == 30
        assert captured_fixed[(absent_employee_id, date(2026, 7, 16))] == absence.id
        assert captured_fixed[(absent_employee_id, date(2026, 7, 17))] == absence.id
        assert (candidate_employee_id, date(2026, 7, 16)) not in captured_fixed
        assert (candidate_employee_id, date(2026, 7, 17)) not in captured_fixed
        assert (candidate_employee_id, date(2026, 7, 18)) in captured_fixed
        assert (candidate_employee_id, date(2026, 7, 16)) in captured_preferred
        absence_rows = session.scalars(
            select(Assignment).where(
                Assignment.version_id == payload["version"]["id"],
                Assignment.employee_id == absent_employee_id,
                Assignment.target_date.in_([date(2026, 7, 16), date(2026, 7, 17)]),
            )
        ).all()
        assert len(absence_rows) == 2
        assert all(item.source == AssignmentSource.ABSENCE for item in absence_rows)
        assert all(
            item.metadata_json["absence_range"] == {
                "start_date": "2026-07-16",
                "end_date": "2026-07-17",
            }
            for item in absence_rows
        )
        assert all(
            item.metadata_json["holiday_target_adjustment"] == {
                "employee_id": absent_employee_id,
                "deducted_units": 2,
                "original_target_units": 30,
                "adjusted_target_units": 28,
            }
            for item in absence_rows
        )


def test_record_absence_ignores_part_time_holiday_feasibility(
    app, client, simple_period: str, monkeypatch
) -> None:
    from datetime import date, timedelta

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import (
        AssignmentSource,
        EmploymentType,
        SolverStatus,
        VersionStatus,
    )
    from shift_planner.models import (
        Assignment,
        Employee,
        PeriodEmployeeSetting,
        SchedulePeriod,
        ScheduleVersion,
        ShiftType,
    )

    generate_called = False
    captured_holiday_overrides: dict[str, int] = {}

    def fake_generate_schedule(
        period_id,
        *,
        holiday_target_overrides=None,
        save=True,
        **kwargs,
    ):
        del kwargs, save
        nonlocal generate_called, captured_holiday_overrides
        generate_called = True
        captured_holiday_overrides = dict(holiday_target_overrides or {})
        session = get_session()
        part_employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert part_employee is not None
        assert absence_shift is not None
        version = ScheduleVersion(
            period_id=period_id,
            version_number=51,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="part-absence-holiday-skip-test",
        )
        session.add(version)
        session.flush()
        session.add(
            Assignment(
                version_id=version.id,
                employee_id=part_employee.id,
                target_date=date(2026, 7, 16),
                shift_type_id=absence_shift.id,
                symbol_snapshot=absence_shift.symbol,
                source=AssignmentSource.GENERATED,
            )
        )
        session.commit()
        return {"version": version.to_dict(), "status": "SUCCESS", "message": "ok"}

    monkeypatch.setattr("shift_planner.services.versions.generate_schedule", fake_generate_schedule)

    with app.app_context():
        session = get_session()
        period = session.get(SchedulePeriod, simple_period)
        part_employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        other_employee = session.scalar(select(Employee).where(Employee.code == "E02"))
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert period is not None
        assert part_employee is not None
        assert other_employee is not None
        assert rest_shift is not None
        assert day_shift is not None
        part_employee.employment_type = EmploymentType.PART_TIME
        part_setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period,
                PeriodEmployeeSetting.employee_id == part_employee.id,
            )
        )
        other_setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period,
                PeriodEmployeeSetting.employee_id == other_employee.id,
            )
        )
        assert part_setting is not None
        assert other_setting is not None
        part_setting.holiday_target_units = 0
        other_setting.holiday_target_units = 0
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=50,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="part-absence-holiday-source",
        )
        session.add(version)
        session.flush()
        current = period.start_date
        while current <= period.end_date:
            session.add(
                Assignment(
                    version_id=version.id,
                    employee_id=part_employee.id,
                    target_date=current,
                    shift_type_id=rest_shift.id,
                    symbol_snapshot=rest_shift.symbol,
                    source=AssignmentSource.GENERATED,
                )
            )
            session.add(
                Assignment(
                    version_id=version.id,
                    employee_id=other_employee.id,
                    target_date=current,
                    shift_type_id=day_shift.id,
                    symbol_snapshot=day_shift.symbol,
                    source=AssignmentSource.GENERATED,
                )
            )
            current += timedelta(days=1)
        session.commit()
        version_id = version.id
        part_employee_id = part_employee.id

    response = client.post(
        f"/api/versions/{version_id}/absence",
        json={"employee_id": part_employee_id, "target_date": "2026-07-16"},
    )

    assert response.status_code == 201
    assert generate_called is True
    assert captured_holiday_overrides == {}
    payload = response.get_json()
    assert payload["absence_holiday_target_adjustment"]["deducted_units"] == 0


def test_record_absence_holiday_issues_are_structured_and_exclude_part_time(
    app, client, simple_period: str
) -> None:
    from datetime import timedelta

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, EmploymentType, SolverStatus, VersionStatus
    from shift_planner.models import (
        Assignment,
        Employee,
        PeriodEmployeeSetting,
        SchedulePeriod,
        ScheduleVersion,
        ShiftType,
    )

    with app.app_context():
        session = get_session()
        period = session.get(SchedulePeriod, simple_period)
        part_employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        full_employee = session.scalar(select(Employee).where(Employee.code == "E02"))
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assert period is not None
        assert part_employee is not None
        assert full_employee is not None
        assert rest_shift is not None
        part_employee.employment_type = EmploymentType.PART_TIME
        for employee in (part_employee, full_employee):
            setting = session.scalar(
                select(PeriodEmployeeSetting).where(
                    PeriodEmployeeSetting.period_id == simple_period,
                    PeriodEmployeeSetting.employee_id == employee.id,
                )
            )
            assert setting is not None
            setting.holiday_target_units = 0
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=52,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="structured-absence-holiday-source",
        )
        session.add(version)
        session.flush()
        current = period.start_date
        while current <= period.end_date:
            for employee in (part_employee, full_employee):
                session.add(
                    Assignment(
                        version_id=version.id,
                        employee_id=employee.id,
                        target_date=current,
                        shift_type_id=rest_shift.id,
                        symbol_snapshot=rest_shift.symbol,
                        source=AssignmentSource.GENERATED,
                    )
                )
            current += timedelta(days=1)
        session.commit()
        version_id = version.id
        part_employee_id = part_employee.id
        full_employee_id = full_employee.id

    response = client.post(
        f"/api/versions/{version_id}/absence",
        json={"employee_id": part_employee_id, "target_date": "2026-07-16"},
    )

    assert response.status_code == 422
    payload = response.get_json()
    assert payload["error"] == "欠勤補充を実行できません。表示された試行結果を確認してください。"
    assert "ほか" not in payload["error"]
    assert "希望休" not in payload["error"]
    assert payload["holiday_issues"]
    assert all(
        item["employment_type"] != EmploymentType.PART_TIME.value
        for item in payload["holiday_issues"]
    )
    assert {item["employee_id"] for item in payload["holiday_issues"]} == {full_employee_id}
    assert all("holiday_issues" in attempt for attempt in payload["attempts"])


def test_record_absence_falls_back_to_start_through_period_end(
    app, client, simple_period: str, monkeypatch
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, SolverStatus, VersionStatus
    from shift_planner.models import Assignment, Employee, ScheduleVersion, ShiftType

    captured_fixed_calls: list[dict[tuple[str, date], str]] = []

    def fake_generate_schedule(
        period_id,
        *,
        fixed_assignments=None,
        reason="生成",
        **kwargs,
    ):
        del kwargs, reason
        session = get_session()
        fixed = dict(fixed_assignments or {})
        captured_fixed_calls.append(fixed)
        employees = session.scalars(select(Employee).order_by(Employee.code)).all()
        employee_a = next(item for item in employees if item.code == "E01")
        employee_b = next(item for item in employees if item.code == "E02")
        if (employee_b.id, date(2026, 7, 19)) in fixed:
            return {
                "status": "INFEASIBLE",
                "message": "minimal window keeps 7/19 fixed",
                "elapsed_seconds": 0,
            }
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert absence_shift is not None
        assert day_shift is not None
        version = ScheduleVersion(
            period_id=period_id,
            version_number=31,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-start-fallback-test",
        )
        session.add(version)
        session.flush()
        for employee, target_date, shift in (
            (employee_a, date(2026, 7, 16), day_shift),
            (employee_a, date(2026, 7, 17), absence_shift),
            (employee_a, date(2026, 7, 18), absence_shift),
            (employee_a, date(2026, 7, 19), day_shift),
            (employee_b, date(2026, 7, 16), day_shift),
            (employee_b, date(2026, 7, 17), day_shift),
            (employee_b, date(2026, 7, 18), day_shift),
            (employee_b, date(2026, 7, 19), day_shift),
        ):
            session.add(
                Assignment(
                    version_id=version.id,
                    employee_id=employee.id,
                    target_date=target_date,
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                )
            )
        session.commit()
        return {"version": version.to_dict(), "status": "SUCCESS", "message": "ok"}

    monkeypatch.setattr("shift_planner.services.versions.generate_schedule", fake_generate_schedule)

    with app.app_context():
        session = get_session()
        employee_a = session.scalar(select(Employee).where(Employee.code == "E01"))
        employee_b = session.scalar(select(Employee).where(Employee.code == "E02"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee_a is not None
        assert employee_b is not None
        assert day_shift is not None
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=30,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-start-fallback-source",
        )
        session.add(version)
        session.flush()
        for target_date in (
            date(2026, 7, 16),
            date(2026, 7, 17),
            date(2026, 7, 18),
            date(2026, 7, 19),
        ):
            for employee in (employee_a, employee_b):
                session.add(
                    Assignment(
                        version_id=version.id,
                        employee_id=employee.id,
                        target_date=target_date,
                        shift_type_id=day_shift.id,
                        symbol_snapshot=day_shift.symbol,
                        source=AssignmentSource.GENERATED,
                    )
                )
        session.commit()
        version_id = version.id
        absent_employee_id = employee_a.id
        candidate_employee_id = employee_b.id

    response = client.post(
        f"/api/versions/{version_id}/absence",
        json={
            "employee_id": absent_employee_id,
            "start_date": "2026-07-17",
            "end_date": "2026-07-18",
        },
    )

    assert response.status_code == 201
    payload = response.get_json()
    assert [attempt["label"] for attempt in payload["absence_attempts"]] == [
        "最小範囲 / 直接候補",
        "開始日以降 / 直接候補",
    ]
    assert payload["absence_candidate_stage"] == "開始日以降 / 直接候補"
    assert payload["absence_range"] == {
        "start_date": "2026-07-17",
        "end_date": "2026-07-18",
    }
    assert payload["recalculation_window"] == {
        "start_date": "2026-07-17",
        "end_date": "2026-08-15",
    }
    assert len(captured_fixed_calls) == 2
    first_fixed, fallback_fixed = captured_fixed_calls
    assert (candidate_employee_id, date(2026, 7, 19)) in first_fixed
    assert (candidate_employee_id, date(2026, 7, 19)) not in fallback_fixed
    assert (absent_employee_id, date(2026, 7, 16)) in fallback_fixed
    with app.app_context():
        session = get_session()
        absence_rows = session.scalars(
            select(Assignment).where(
                Assignment.version_id == payload["version"]["id"],
                Assignment.employee_id == absent_employee_id,
                Assignment.source == AssignmentSource.ABSENCE,
            )
        ).all()
        assert [item.target_date for item in absence_rows] == [
            date(2026, 7, 17),
            date(2026, 7, 18),
        ]


def test_record_absence_returns_and_applies_staffing_group_relaxation(
    app, client, simple_period: str, monkeypatch
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, RuleScope, SolverStatus, VersionStatus
    from shift_planner.models import (
        Assignment,
        Employee,
        ScheduleVersion,
        ShiftType,
        StaffingGroupRule,
        StaffingGroupRuleMember,
    )

    generate_calls: list[dict[tuple[str, date], int]] = []
    soft_group_calls: list[bool] = []
    change_penalty_calls: list[int | None] = []
    relaxation_key: tuple[str, date] | None = None

    def fake_generate_schedule(
        period_id,
        *,
        staffing_group_relaxations=None,
        soft_staffing_groups=False,
        change_penalty_weight=None,
        save=True,
        fixed_assignments=None,
        reason="生成",
        **kwargs,
    ):
        del kwargs, fixed_assignments, reason
        relaxations = dict(staffing_group_relaxations or {})
        generate_calls.append(relaxations)
        soft_group_calls.append(soft_staffing_groups)
        change_penalty_calls.append(change_penalty_weight)
        if relaxation_key is None or relaxation_key not in relaxations:
            return {"status": "INFEASIBLE", "message": "group too tight", "elapsed_seconds": 0}
        if not save:
            return {"status": "SUCCESS", "assignments": {}, "elapsed_seconds": 0}
        session = get_session()
        employees = session.scalars(select(Employee).order_by(Employee.code)).all()
        employee_a = next(item for item in employees if item.code == "E01")
        employee_b = next(item for item in employees if item.code == "E02")
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert absence_shift is not None
        assert day_shift is not None
        version = ScheduleVersion(
            period_id=period_id,
            version_number=41,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-group-relaxation-test",
        )
        session.add(version)
        session.flush()
        for employee, target_date, shift in (
            (employee_a, date(2026, 7, 16), absence_shift),
            (employee_b, date(2026, 7, 16), day_shift),
        ):
            session.add(
                Assignment(
                    version_id=version.id,
                    employee_id=employee.id,
                    target_date=target_date,
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                )
            )
        session.commit()
        assert relaxation_key is not None
        return {
            "version": version.to_dict(),
            "status": "SUCCESS",
            "message": "ok",
            "staffing_group_shortfalls": [
                {
                    "rule_id": relaxation_key[0],
                    "group_name": group.name,
                    "target_date": relaxation_key[1].isoformat(),
                    "required_count": 2,
                    "actual_count": 1,
                    "shortage_count": 1,
                    "member_shifts": [day_shift.symbol],
                }
            ],
        }

    monkeypatch.setattr("shift_planner.services.versions.generate_schedule", fake_generate_schedule)

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert shift is not None
        group = StaffingGroupRule(
            name="欠勤補充テストグループ",
            scope=RuleScope.DATE,
            target_date=date(2026, 7, 16),
            min_count=2,
            active=True,
        )
        group.members = [StaffingGroupRuleMember(shift_type_id=shift.id)]
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=40,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-group-relaxation-source",
        )
        session.add_all([group, version])
        session.flush()
        session.add(
            Assignment(
                version_id=version.id,
                employee_id=employee.id,
                target_date=date(2026, 7, 16),
                shift_type_id=shift.id,
                symbol_snapshot=shift.symbol,
                source=AssignmentSource.GENERATED,
            )
        )
        session.commit()
        group_id = group.id
        relaxation_key = (group_id, date(2026, 7, 16))
        version_id = version.id
        employee_id = employee.id

    failed = client.post(
        f"/api/versions/{version_id}/absence",
        json={"employee_id": employee_id, "target_date": "2026-07-16"},
    )
    assert failed.status_code == 422
    failed_payload = failed.get_json()
    assert failed_payload["error"] == "欠勤補充を実行できません。表示された試行結果を確認してください。"
    assert "希望休" not in failed_payload["error"]
    assert failed_payload["relaxation_candidates"] == [
        {
            "rule_id": group_id,
            "group_name": "欠勤補充テストグループ",
            "target_date": "2026-07-16",
            "current_min_count": 2,
            "min_count": 1,
            "member_shifts": [shift.symbol],
            "message": "2026-07-16の勤務グループ「欠勤補充テストグループ」は2→1に下げると解ける可能性があります。",
        }
    ]

    succeeded = client.post(
        f"/api/versions/{version_id}/absence",
        json={
            "employee_id": employee_id,
            "target_date": "2026-07-16",
            "staffing_group_relaxations": [
                {"rule_id": group_id, "target_date": "2026-07-16", "min_count": 1}
            ],
        },
    )
    assert succeeded.status_code == 201
    payload = succeeded.get_json()
    assert payload["staffing_group_relaxations"][0]["rule_id"] == group_id
    assert payload["staffing_group_shortfalls"][0]["rule_id"] == group_id
    assert payload["staffing_group_shortfalls"][0]["shortage_count"] == 1
    assert (group_id, date(2026, 7, 16)) in generate_calls[-1]
    assert soft_group_calls[-1] is True
    assert change_penalty_calls[-1] == 20_000
    with app.app_context():
        session = get_session()
        unchanged_group = session.get(StaffingGroupRule, group_id)
        assert unchanged_group is not None
        assert unchanged_group.min_count == 2
        absence_row = session.scalar(
            select(Assignment).where(
                Assignment.version_id == payload["version"]["id"],
                Assignment.employee_id == employee_id,
                Assignment.source == AssignmentSource.ABSENCE,
            )
        )
        assert absence_row is not None
        assert absence_row.metadata_json["staffing_group_relaxations"][0]["min_count"] == 1
        assert absence_row.metadata_json["staffing_group_shortfalls"][0]["shortage_count"] == 1


def test_record_absence_releases_night_successor_days(
    app, client, simple_period: str, monkeypatch
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, RequestType, SolverStatus, VersionStatus
    from shift_planner.models import Assignment, Employee, ScheduleVersion, ShiftRequest, ShiftType

    captured_fixed: dict[tuple[str, date], str] = {}
    captured_preferred: dict[tuple[str, date], str] = {}
    captured_request_overrides: dict[tuple[str, date], str | None] = {}

    def fake_generate_schedule(
        period_id,
        *,
        fixed_assignments=None,
        preferred_assignments=None,
        request_overrides=None,
        reason="生成",
        **kwargs,
    ):
        del kwargs, reason
        nonlocal captured_fixed, captured_preferred, captured_request_overrides
        session = get_session()
        captured_fixed = dict(fixed_assignments or {})
        captured_preferred = dict(preferred_assignments or {})
        captured_request_overrides = dict(request_overrides or {})
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assert absence_shift is not None
        assert day_shift is not None
        assert rest_shift is not None
        employees = session.scalars(select(Employee).order_by(Employee.code)).all()
        employee_a = next(item for item in employees if item.code == "E01")
        employee_b = next(item for item in employees if item.code == "E02")
        version = ScheduleVersion(
            period_id=period_id,
            version_number=21,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-night-successor-test",
        )
        session.add(version)
        session.flush()
        for employee, target_date, shift in (
            (employee_a, date(2026, 7, 16), absence_shift),
            (employee_a, date(2026, 7, 17), day_shift),
            (employee_a, date(2026, 7, 18), rest_shift),
            (employee_b, date(2026, 7, 16), day_shift),
            (employee_b, date(2026, 7, 17), day_shift),
            (employee_b, date(2026, 7, 18), day_shift),
        ):
            session.add(
                Assignment(
                    version_id=version.id,
                    employee_id=employee.id,
                    target_date=target_date,
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                )
            )
        session.commit()
        return {"version": version.to_dict(), "status": "SUCCESS", "message": "ok"}

    monkeypatch.setattr("shift_planner.services.versions.generate_schedule", fake_generate_schedule)

    with app.app_context():
        session = get_session()
        employee_a = session.scalar(select(Employee).where(Employee.code == "E01"))
        employee_b = session.scalar(select(Employee).where(Employee.code == "E02"))
        night_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_NIGHT"))
        post_night_shift = session.scalar(select(ShiftType).where(ShiftType.code == "POST_NIGHT"))
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee_a is not None
        assert employee_b is not None
        assert night_shift is not None
        assert post_night_shift is not None
        assert rest_shift is not None
        assert day_shift is not None
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=20,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-night-successor-source",
        )
        session.add(version)
        session.flush()
        for employee, target_date, shift in (
            (employee_a, date(2026, 7, 16), night_shift),
            (employee_a, date(2026, 7, 17), post_night_shift),
            (employee_a, date(2026, 7, 18), rest_shift),
            (employee_b, date(2026, 7, 16), day_shift),
            (employee_b, date(2026, 7, 17), day_shift),
            (employee_b, date(2026, 7, 18), day_shift),
        ):
            session.add(
                Assignment(
                    version_id=version.id,
                    employee_id=employee.id,
                    target_date=target_date,
                    shift_type_id=shift.id,
                    symbol_snapshot=shift.symbol,
                    source=AssignmentSource.GENERATED,
                )
            )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee_a.id,
                target_date=date(2026, 7, 16),
                request_type=RequestType.OFF,
                source="UI",
            )
        )
        session.commit()
        version_id = version.id
        absent_employee_id = employee_a.id
        other_employee_id = employee_b.id

    response = client.post(
        f"/api/versions/{version_id}/absence",
        json={
            "employee_id": absent_employee_id,
            "start_date": "2026-07-16",
            "end_date": "2026-07-16",
        },
    )

    assert response.status_code == 201
    payload = response.get_json()
    assert payload["absence_range"] == {
        "start_date": "2026-07-16",
        "end_date": "2026-07-16",
    }
    assert payload["recalculation_window"] == {
        "start_date": "2026-07-16",
        "end_date": "2026-07-18",
    }
    assert [item["target_date"] for item in payload["dependent_successor_dates"]] == [
        "2026-07-17",
        "2026-07-18",
    ]
    with app.app_context():
        session = get_session()
        absence = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert absence is not None
        assert captured_fixed[(absent_employee_id, date(2026, 7, 16))] == absence.id
        assert captured_request_overrides == {
            (absent_employee_id, date(2026, 7, 16)): absence.id
        }
        assert (absent_employee_id, date(2026, 7, 17)) not in captured_fixed
        assert (absent_employee_id, date(2026, 7, 18)) not in captured_fixed
        assert (absent_employee_id, date(2026, 7, 17)) in captured_preferred
        assert (absent_employee_id, date(2026, 7, 18)) in captured_preferred
        assert (other_employee_id, date(2026, 7, 17)) in captured_fixed
        absence_rows = session.scalars(
            select(Assignment).where(
                Assignment.version_id == payload["version"]["id"],
                Assignment.employee_id == absent_employee_id,
                Assignment.source == AssignmentSource.ABSENCE,
            )
        ).all()
        assert [item.target_date for item in absence_rows] == [date(2026, 7, 16)]
        assert absence_rows[0].metadata_json["recalculation_window"] == {
            "start_date": "2026-07-16",
            "end_date": "2026-07-18",
        }


def test_record_absence_uses_configured_total_time_limit(
    app, client, simple_period: str, monkeypatch
) -> None:
    from dataclasses import replace
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, SolverStatus, VersionStatus
    from shift_planner.models import Assignment, Employee, ScheduleVersion, ShiftType

    time_limits: list[float] = []

    def fake_generate_schedule(
        period_id,
        *,
        time_limit_seconds=300,
        fixed_assignments=None,
        reason="生成",
        **kwargs,
    ):
        del period_id, fixed_assignments, reason, kwargs
        time_limits.append(time_limit_seconds)
        return {"status": "INFEASIBLE", "message": "no solution", "elapsed_seconds": 0}

    monkeypatch.setattr("shift_planner.services.versions.generate_schedule", fake_generate_schedule)
    monkeypatch.setattr("shift_planner.services.versions.time.monotonic", lambda: 100.0)
    app.config["APP_CONFIG"] = replace(
        app.config["APP_CONFIG"],
        solver_time_limit_seconds=7,
    )

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert shift is not None
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-time-limit-source",
        )
        session.add(version)
        session.flush()
        session.add(
            Assignment(
                version_id=version.id,
                employee_id=employee.id,
                target_date=date(2026, 7, 16),
                shift_type_id=shift.id,
                symbol_snapshot=shift.symbol,
                source=AssignmentSource.GENERATED,
            )
        )
        session.commit()
        version_id = version.id
        employee_id = employee.id

    response = client.post(
        f"/api/versions/{version_id}/absence",
        json={
            "employee_id": employee_id,
            "target_date": "2026-07-16",
        },
    )

    assert response.status_code == 422
    assert time_limits
    assert set(time_limits) == {7}


def test_request_replace_rejects_part_time_only_shift_for_full_time(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import RequestType
    from shift_planner.models import Employee, ShiftType

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        assert employee is not None
        assert shift is not None
        employee_id = employee.id
        shift_id = shift.id

    response = client.put(
        f"/api/periods/{simple_period}/requests",
        json=[
            {
                "employee_id": employee_id,
                "target_date": date(2026, 7, 16).isoformat(),
                "request_type": RequestType.SHIFT.value,
                "shift_type_id": shift_id,
            }
        ],
    )

    assert response.status_code == 400
    assert "パート限定勤務" in response.get_json()["error"]


def test_request_replace_reports_automatic_weekday_ban_override(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import RequestType, ShiftCategory
    from shift_planner.models import Employee, EmployeeWeekdayShiftCategoryBan, ShiftType

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert shift is not None
        session.add(
            EmployeeWeekdayShiftCategoryBan(
                employee_id=employee.id,
                nth=1,
                weekday=1,
                category=ShiftCategory.DAY,
            )
        )
        session.commit()
        employee_id = employee.id
        employee_name = employee.name
        shift_id = shift.id
        shift_symbol = shift.symbol

    response = client.put(
        f"/api/periods/{simple_period}/requests",
        json=[
            {
                "employee_id": employee_id,
                "target_date": date(2026, 8, 4).isoformat(),
                "request_type": RequestType.SHIFT.value,
                "shift_type_id": shift_id,
            }
        ],
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ban_overrides"] == payload["constraint_issues"]
    assert payload["ban_overrides"][0]["message"] == (
        f"{employee_name} 2026-08-04 {shift_symbol}: "
        "第1火曜の日勤禁止を勤務希望により一時解除しました。"
    )


def test_request_replace_reports_single_day_cross_floor_override(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import RequestType
    from shift_planner.models import Employee, ShiftType

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "4_DAY"))
        assert employee is not None
        assert shift is not None
        employee.can_cross_floor_support = False
        session.commit()
        employee_id = employee.id
        employee_name = employee.name
        shift_id = shift.id
        shift_symbol = shift.symbol

    response = client.put(
        f"/api/periods/{simple_period}/requests",
        json=[
            {
                "employee_id": employee_id,
                "target_date": date(2026, 7, 16).isoformat(),
                "request_type": RequestType.SHIFT.value,
                "shift_type_id": shift_id,
            }
        ],
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ban_overrides"] == payload["constraint_issues"]
    assert payload["ban_overrides"][0]["code"] == "REQUEST_FLOOR_OVERRIDDEN"
    assert payload["ban_overrides"][0]["message"] == (
        f"{employee_name} 2026-07-16 {shift_symbol}: "
        f"所属外の勤務「{shift_symbol}」を勤務希望によりこの日だけ許可しました。"
    )


def test_request_replace_saves_external_night_leaders_in_same_transaction(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import RequestType
    from shift_planner.models import Employee, ExternalNightLeader, ShiftRequest, ShiftType

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert shift is not None
        employee_id = employee.id
        shift_id = shift.id

    response = client.put(
        f"/api/periods/{simple_period}/requests",
        json={
            "requests": [
                {
                    "employee_id": employee_id,
                    "target_date": date(2026, 7, 16).isoformat(),
                    "request_type": RequestType.SHIFT.value,
                    "shift_type_id": shift_id,
                }
            ],
            "external_night_leaders": [
                {"target_date": "2026-07-16", "name": "外部担当"}
            ],
        },
    )

    assert response.status_code == 200
    assert response.get_json()["updated_external_night_leaders"] == 1
    with app.app_context():
        session = get_session()
        saved_request = session.scalar(
            select(ShiftRequest).where(ShiftRequest.period_id == simple_period)
        )
        saved_leader = session.scalar(
            select(ExternalNightLeader).where(
                ExternalNightLeader.period_id == simple_period,
                ExternalNightLeader.target_date == date(2026, 7, 16),
            )
        )
        assert saved_request is not None
        assert saved_request.shift_type_id == shift_id
        assert saved_leader is not None
        assert saved_leader.name == "外部担当"


def test_request_replace_does_not_partially_save_external_night_leaders(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import delete, select

    from shift_planner.db import get_session
    from shift_planner.models import ExternalNightLeader

    with app.app_context():
        session = get_session()
        session.execute(
            delete(ExternalNightLeader).where(
                ExternalNightLeader.period_id == simple_period
            )
        )
        session.add(
            ExternalNightLeader(
                period_id=simple_period,
                target_date=date(2026, 7, 16),
                name="保存済み担当",
            )
        )
        session.commit()

    response = client.put(
        f"/api/periods/{simple_period}/requests",
        json={
            "requests": [
                {
                    "employee_id": "missing-employee",
                    "target_date": "2026-07-16",
                    "request_type": "OFF",
                }
            ],
            "external_night_leaders": [
                {"target_date": "2026-07-16", "name": "更新予定担当"}
            ],
        },
    )

    assert response.status_code == 400
    with app.app_context():
        saved = get_session().scalars(
            select(ExternalNightLeader).where(
                ExternalNightLeader.period_id == simple_period
            )
        ).all()
        assert [(item.target_date, item.name) for item in saved] == [
            (date(2026, 7, 16), "保存済み担当")
        ]


def test_request_day_shift_types_are_seeded(client) -> None:
    shift_types = client.get("/api/bootstrap").get_json()["shift_types"]
    full_time_request_day = next(
        item for item in shift_types if item["code"] == "FULL_TIME_REQUEST_DAY"
    )
    part_time_request_day = next(
        item for item in shift_types if item["code"] == "PART_TIME_REQUEST_DAY"
    )

    assert full_time_request_day["name"] == "正社員希望日勤"
    assert full_time_request_day["symbol"] == "○"
    assert full_time_request_day["category"] == "DAY"
    assert full_time_request_day["floor"] == "COMMON"
    assert full_time_request_day["counts_as_work_day"] is True
    assert full_time_request_day["counts_toward_staffing"] is False
    assert full_time_request_day["request_only"] is True
    assert full_time_request_day["part_time_only"] is False
    assert part_time_request_day["name"] == "パート希望日勤"
    assert part_time_request_day["symbol"] == "☆"
    assert part_time_request_day["counts_as_work_day"] is True
    assert part_time_request_day["counts_toward_staffing"] is False
    assert part_time_request_day["request_only"] is True
    assert part_time_request_day["part_time_only"] is True


def test_request_replace_rejects_full_time_request_day_for_part_time(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import EmploymentType, Floor, RequestType
    from shift_planner.models import Employee, ShiftType

    with app.app_context():
        session = get_session()
        employee = Employee(
            code="P01",
            name="パート希望日勤拒否",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.COMMON,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(employee)
        session.flush()
        shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "FULL_TIME_REQUEST_DAY")
        )
        assert shift is not None
        employee_id = employee.id
        shift_id = shift.id
        session.commit()

    response = client.put(
        f"/api/periods/{simple_period}/requests",
        json=[
            {
                "employee_id": employee_id,
                "target_date": date(2026, 7, 16).isoformat(),
                "request_type": RequestType.SHIFT.value,
                "shift_type_id": shift_id,
            }
        ],
    )

    assert response.status_code == 400
    assert "正社員希望日勤" in response.get_json()["error"]


def test_request_replace_accepts_request_day_shifts_for_matching_employment_type(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import EmploymentType, Floor, RequestType
    from shift_planner.models import Employee, ShiftRequest, ShiftType

    with app.app_context():
        session = get_session()
        full_time = session.scalar(select(Employee).where(Employee.code == "E01"))
        part_time = Employee(
            code="P03",
            name="パート希望日勤保存",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.COMMON,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(part_time)
        session.flush()
        full_time_shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "FULL_TIME_REQUEST_DAY")
        )
        part_time_shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "PART_TIME_REQUEST_DAY")
        )
        assert full_time is not None
        assert full_time_shift is not None
        assert part_time_shift is not None
        full_time_id = full_time.id
        part_time_id = part_time.id
        full_time_shift_id = full_time_shift.id
        part_time_shift_id = part_time_shift.id
        session.commit()

    response = client.put(
        f"/api/periods/{simple_period}/requests",
        json=[
            {
                "employee_id": full_time_id,
                "target_date": date(2026, 7, 16).isoformat(),
                "request_type": RequestType.SHIFT.value,
                "shift_type_id": full_time_shift_id,
            },
            {
                "employee_id": part_time_id,
                "target_date": date(2026, 7, 16).isoformat(),
                "request_type": RequestType.SHIFT.value,
                "shift_type_id": part_time_shift_id,
            },
        ],
    )

    assert response.status_code == 200
    with app.app_context():
        rows = get_session().scalars(
            select(ShiftRequest).where(ShiftRequest.period_id == simple_period)
        ).all()
    assert {
        (item.employee_id, item.shift_type_id)
        for item in rows
        if item.request_type == RequestType.SHIFT
    } == {
        (full_time_id, full_time_shift_id),
        (part_time_id, part_time_shift_id),
    }


def test_edit_version_rejects_part_time_only_shift_for_full_time(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import func, select

    from shift_planner.db import get_session
    from shift_planner.models import Employee, ScheduleVersion, ShiftType
    from shift_planner.services.solver import generate_schedule

    with app.app_context():
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in result
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        assert employee is not None
        assert shift is not None
        source_version_id = result["version"]["id"]
        before_count = session.scalar(select(func.count(ScheduleVersion.id))) or 0
        employee_id = employee.id
        shift_id = shift.id

    response = client.post(
        f"/api/versions/{source_version_id}/edit",
        json={
            "reason": "part-time-only rejection test",
            "edits": [
                {
                    "employee_id": employee_id,
                    "target_date": date(2026, 7, 16).isoformat(),
                    "shift_type_id": shift_id,
                    "fixed": True,
                }
            ],
        },
    )

    assert response.status_code == 422
    payload = response.get_json()
    assert "validation_errors" in payload
    with app.app_context():
        count = get_session().scalar(select(func.count(ScheduleVersion.id))) or 0
    assert count == before_count


def test_edit_version_rejects_full_time_request_day_for_part_time(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import func, select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, EmploymentType, Floor
    from shift_planner.models import (
        Assignment,
        Employee,
        PeriodEmployeeSetting,
        ScheduleVersion,
        ShiftType,
    )
    from shift_planner.services.solver import generate_schedule

    with app.app_context():
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in result
        session = get_session()
        period = session.get(ScheduleVersion, result["version"]["id"]).period
        employee = Employee(
            code="P02",
            name="パート手動編集拒否",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.COMMON,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(employee)
        session.flush()
        session.add(
            PeriodEmployeeSetting(
                period_id=period.id,
                employee_id=employee.id,
                holiday_target_units=0,
                paid_leave_target_units=0,
            )
        )
        shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "FULL_TIME_REQUEST_DAY")
        )
        rest = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assert shift is not None
        assert rest is not None
        session.add(
            Assignment(
                version_id=result["version"]["id"],
                employee_id=employee.id,
                shift_type_id=rest.id,
                target_date=date(2026, 7, 16),
                symbol_snapshot=rest.symbol,
                source=AssignmentSource.GENERATED,
            )
        )
        session.commit()
        source_version_id = result["version"]["id"]
        before_count = session.scalar(select(func.count(ScheduleVersion.id))) or 0
        employee_id = employee.id
        shift_id = shift.id

    response = client.post(
        f"/api/versions/{source_version_id}/edit",
        json={
            "reason": "full-time request day rejection test",
            "edits": [
                {
                    "employee_id": employee_id,
                    "target_date": date(2026, 7, 16).isoformat(),
                    "shift_type_id": shift_id,
                    "fixed": True,
                }
            ],
        },
    )

    assert response.status_code == 422
    payload = response.get_json()
    assert "validation_errors" in payload
    assert any("正社員希望日勤" in item for item in payload["validation_errors"])
    with app.app_context():
        count = get_session().scalar(select(func.count(ScheduleVersion.id))) or 0
    assert count == before_count


def test_request_replace_allows_inactive_employee_requests(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import RequestType
    from shift_planner.models import Employee, ShiftRequest

    with app.app_context():
        session = get_session()
        inactive = session.scalar(select(Employee).where(Employee.code == "E01"))
        active = session.scalar(select(Employee).where(Employee.code == "E02"))
        assert inactive is not None
        assert active is not None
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
        inactive_id = inactive.id
        active_id = active.id

    updated = client.put(
        f"/api/periods/{simple_period}/requests",
        json=[
            {
                "employee_id": active_id,
                "target_date": "2026-07-21",
                "request_type": "PAID_LEAVE",
                "shift_type_id": None,
                "note": None,
            }
        ],
    )
    assert updated.status_code == 200
    requests = client.get(f"/api/periods/{simple_period}").get_json()["requests"]
    assert {
        (item["employee_id"], item["target_date"], item["request_type"])
        for item in requests
    } == {
        (active_id, "2026-07-21", "PAID_LEAVE"),
    }

    accepted = client.put(
        f"/api/periods/{simple_period}/requests",
        json=[
            {
                "employee_id": inactive_id,
                "target_date": "2026-07-22",
                "request_type": "OFF",
                "shift_type_id": None,
                "note": None,
            }
        ],
    )
    assert accepted.status_code == 200
    requests = client.get(f"/api/periods/{simple_period}").get_json()["requests"]
    assert {
        (item["employee_id"], item["target_date"], item["request_type"])
        for item in requests
    } == {
        (inactive_id, "2026-07-22", "OFF"),
    }


def test_request_replace_rejects_outside_employment_period(
    app, client, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.models import Employee

    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        employee.retired_on = date(2026, 7, 20)
        session.commit()
        employee_id = employee.id

    response = client.put(
        f"/api/periods/{simple_period}/requests",
        json=[
            {
                "employee_id": employee_id,
                "target_date": "2026-07-21",
                "request_type": "OFF",
                "shift_type_id": None,
                "note": None,
            }
        ],
    )

    assert response.status_code == 400
    assert "在籍期間外" in response.get_json()["error"]


def test_health_and_page(client) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}

    page = client.get("/")
    assert page.status_code == 200
    page_text = page.get_data(as_text=True)
    assert "シフト生成アプリ" in page_text
    assert "ブーケ" in page_text
    assert "シフトプランナー" not in page_text
    assert "介護施設向け" not in page_text
    assert 'data-view="excel"' not in page_text
    assert 'data-panel="excel"' not in page_text
    assert "Excelテンプレート" not in page_text
    assert "マスターテンプレート取得" not in page_text
    assert 'id="master-import-button"' not in page_text
    assert 'id="master-file"' not in page_text
    assert 'id="request-template-link"' in page_text
    assert 'id="request-import-form"' in page_text
    assert 'id="request-import-button"' in page_text
    assert 'id="request-file"' in page_text
    assert 'id="request-import-error"' in page_text
    assert 'id="restore-initial-settings"' not in page_text
    assert 'id="initial-settings-path"' not in page_text
    assert 'id="initial-settings-state"' not in page_text
    assert "テンプレート取得" in page_text
    assert "Excel入力" in page_text
    assert "希望取込" not in page_text
    assert "マスターExcel<input" not in page_text
    assert "希望Excel<input" not in page_text
    assert 'id="sync-select-folder"' not in page_text
    assert "フォルダを選択" not in page_text
    assert 'id="sync-nas-root-input"' in page_text
    assert 'id="sync-save-path"' in page_text
    assert 'id="sync-status"' in page_text
    assert 'id="sync-pull"' in page_text
    assert 'id="sync-push"' in page_text
    assert "NASへ保存" in page_text
    assert "NASから読込" in page_text
    assert 'id="sync-acquire"' not in page_text
    assert 'id="sync-release"' not in page_text
    assert 'id="sync-force-unlock"' not in page_text
    assert "編集開始" not in page_text
    assert "編集終了" not in page_text
    assert "異常ロック退避" not in page_text
    assert "共有へ反映" not in page_text
    assert "同期して終了" not in page_text
    assert 'id="resolve-local"' not in page_text
    assert 'id="resolve-nas"' not in page_text
    assert 'id="sync-save-folder"' not in page_text
    assert 'id="sync-selected-folder"' not in page_text
    assert "選択中:" not in page_text
    assert 'lang="ja"' in page.get_data(as_text=True)


def test_browser_lifecycle_endpoints_are_safe_in_tests(client) -> None:
    heartbeat = client.post("/api/browser/heartbeat")
    assert heartbeat.status_code == 200
    heartbeat_payload = heartbeat.get_json()
    assert heartbeat_payload["success"] is True
    assert heartbeat_payload["shutdown_enabled"] is False
    assert heartbeat_payload["orphan_timeout_seconds"] == 30 * 60

    closed = client.post("/api/browser/closed")
    assert closed.status_code == 200
    assert closed.get_json() == {"success": True, "shutdown_scheduled": False}


def test_browser_lifecycle_does_not_treat_short_heartbeat_gap_as_orphan() -> None:
    from shift_planner.services import browser_lifecycle

    browser_lifecycle.reset_browser_lifecycle_for_tests()

    assert browser_lifecycle.ORPHAN_TIMEOUT_SECONDS == 30 * 60
    assert browser_lifecycle._heartbeat_is_orphaned(120.0, 0.0) is False
    assert browser_lifecycle._heartbeat_is_orphaned(1799.0, 0.0) is False
    assert browser_lifecycle._heartbeat_is_orphaned(1800.0, 0.0) is True
    assert browser_lifecycle._heartbeat_is_orphaned(1800.0, None) is False


def test_browser_close_shutdown_is_cancelled_by_new_heartbeat(monkeypatch) -> None:
    from shift_planner.services import browser_lifecycle

    browser_lifecycle.reset_browser_lifecycle_for_tests()
    shutdown_reasons: list[str] = []
    monkeypatch.setattr(
        browser_lifecycle,
        "_shutdown_process",
        lambda app, reason: shutdown_reasons.append(reason),
    )

    with browser_lifecycle._lock:
        browser_lifecycle._state.last_heartbeat = 101.0
    browser_lifecycle._shutdown_if_no_new_heartbeat(
        object(),
        scheduled_at=100.0,
        reason="browser-closed",
    )
    assert shutdown_reasons == []

    with browser_lifecycle._lock:
        browser_lifecycle._state.last_heartbeat = 99.0
    browser_lifecycle._shutdown_if_no_new_heartbeat(
        object(),
        scheduled_at=100.0,
        reason="browser-closed",
    )
    assert shutdown_reasons == ["browser-closed"]

    browser_lifecycle.reset_browser_lifecycle_for_tests()


def test_excel_download_names_include_period(client, simple_period: str) -> None:
    request_template = client.get(f"/api/periods/{simple_period}/excel/request-template")
    assert request_template.status_code == 200
    request_disposition = request_template.headers["Content-Disposition"]
    assert "202607" in request_disposition
    assert "2026-07-16" in request_disposition
    assert "2026-08-15" in request_disposition

    generated = client.post(f"/api/periods/{simple_period}/generate")
    assert generated.status_code == 201
    version_id = generated.get_json()["version"]["id"]

    schedule_export = client.get(f"/api/versions/{version_id}/excel")
    assert schedule_export.status_code == 200
    schedule_disposition = schedule_export.headers["Content-Disposition"]
    assert "202607" in schedule_disposition
    assert "2026-07-16" in schedule_disposition
    assert "2026-08-15" in schedule_disposition
    assert "v1" in schedule_disposition


def test_staffing_group_rule_batch_create_update_delete_and_rollback(client) -> None:
    shifts = client.get("/api/bootstrap").get_json()["shift_types"]
    shift_ids = {item["code"]: item["id"] for item in shifts}
    member_ids = [
        shift_ids["FREE_EARLY"],
        shift_ids["3_LATE"],
        shift_ids["EARLY_REST"],
        shift_ids["EARLY_PAID"],
    ]

    created = client.put(
        "/api/staffing-group-rules/batch",
        json={
            "items": [
                {
                    "id": None,
                    "client_id": "new-group",
                    "name": "早出グループ 月曜 1名以上",
                    "member_shift_type_ids": member_ids,
                    "scope": "WEEKDAY",
                    "weekday": 0,
                    "target_date": None,
                    "min_count": 1,
                    "active": True,
                }
            ]
        },
    )
    assert created.status_code == 200
    group = created.get_json()["items"][0]
    assert set(group["member_shift_type_ids"]) == set(member_ids)

    rejected = client.put(
        "/api/staffing-group-rules/batch",
        json={
            "items": [
                {**group, "name": "更新されてはいけない"},
                {
                    "id": None,
                    "client_id": "bad-group",
                    "name": "不正グループ",
                    "member_shift_type_ids": ["missing-shift"],
                    "scope": "WEEKDAY",
                    "weekday": 1,
                    "target_date": None,
                    "min_count": 1,
                    "active": True,
                },
            ]
        },
    )
    assert rejected.status_code == 400
    after_rejected = client.get("/api/staffing-group-rules").get_json()
    assert len(after_rejected) == 1
    assert after_rejected[0]["name"] == "早出グループ 月曜 1名以上"

    deleted = client.put(
        "/api/staffing-group-rules/batch",
        json={"items": [{**group, "deleted": True}]},
    )
    assert deleted.status_code == 200
    assert deleted.get_json()["items"] == []


def test_file_logging_is_configured(app) -> None:
    config = app.config["APP_CONFIG"]
    assert (config.data_dir / "logs" / "shift-planner.log").exists()


def test_period_uses_year_month_and_monthly_holiday_default(client) -> None:
    response = client.post(
        "/api/periods",
        json={
            "year": 2026,
            "month": 7,
            "default_holiday_target_units": 18,
            "default_max_consecutive_days": 5,
        },
    )
    assert response.status_code == 201
    period = response.get_json()
    assert period["start_date"] == "2026-07-16"
    assert period["end_date"] == "2026-08-15"
    assert period["default_holiday_target_units"] == 18


def test_employee_validation(client) -> None:
    response = client.post(
        "/api/employees",
        json={
            "code": "E99",
            "name": "検証職員",
            "employment_type": "FULL_TIME",
            "primary_floor": "3F",
            "night_min": 4,
            "night_target": 3,
            "night_max": 2,
        },
    )
    assert response.status_code == 400


def test_employee_code_order_deactivate_and_delete(client) -> None:
    payload = {
        "name": "自動採番A",
        "employment_type": "FULL_TIME",
        "primary_floor": "3F",
        "night_min": 0,
        "night_target": 4,
        "night_max": 5,
        "can_work_night": True,
        "can_be_night_leader": True,
    }
    first = client.post("/api/employees", json=payload)
    second = client.post("/api/employees", json={**payload, "name": "自動採番B"})
    assert first.status_code == 201
    assert second.status_code == 201
    first_employee = first.get_json()
    second_employee = second.get_json()
    assert first_employee["code"] == "E0001"
    assert second_employee["code"] == "E0002"
    assert first_employee["can_work_night"] is True
    assert first_employee["can_be_night_leader"] is True
    assert first_employee["extra_early_max"] == 1

    reordered = client.put(
        "/api/employees/order",
        json={"employee_ids": [second_employee["id"], first_employee["id"]]},
    )
    assert reordered.status_code == 200
    employees = client.get("/api/employees").get_json()
    assert [item["id"] for item in employees] == [
        second_employee["id"],
        first_employee["id"],
    ]

    update_payload = {
        key: value
        for key, value in first_employee.items()
        if key
        in {
            "code",
            "name",
            "employment_type",
            "primary_floor",
            "active",
            "display_order",
            "hired_on",
            "retired_on",
            "max_consecutive_days",
            "night_min",
            "night_target",
            "night_max",
            "can_work_night",
            "can_be_night_leader",
            "can_after_night_work",
            "can_extra_early",
            "extra_early_max",
        }
    }
    updated = client.put(
        f"/api/employees/{first_employee['id']}",
        json={**update_payload, "active": False},
    )
    assert updated.status_code == 200
    assert updated.get_json()["active"] is False
    deleted = client.delete(f"/api/employees/{first_employee['id']}")
    assert deleted.status_code == 200


def test_monthly_default_preserves_employee_override(client) -> None:
    employee = client.post(
        "/api/employees",
        json={
            "name": "公休検証",
            "employment_type": "FULL_TIME",
            "primary_floor": "3F",
        },
    ).get_json()
    following_employee = client.post(
        "/api/employees",
        json={
            "name": "月既定追従",
            "employment_type": "FULL_TIME",
            "primary_floor": "4F",
        },
    ).get_json()
    period = client.post(
        "/api/periods",
        json={"year": 2026, "month": 9, "default_holiday_target_units": 18},
    ).get_json()
    detail = client.get(f"/api/periods/{period['id']}").get_json()
    setting = next(
        item for item in detail["employee_settings"] if item["employee_id"] == employee["id"]
    )
    assert setting["holiday_target_units"] == 18
    assert setting["holiday_overridden"] is False

    client.put(
        f"/api/periods/{period['id']}/employee-settings",
        json=[
            {
                "employee_id": employee["id"],
                "holiday_target_units": 20,
                "paid_leave_target_units": 2,
                "max_consecutive_days_override": 4,
                "holiday_overridden": True,
            }
        ],
    )
    client.put(
        f"/api/periods/{period['id']}/defaults",
        json={"default_holiday_target_units": 22},
    )
    updated = client.get(f"/api/periods/{period['id']}").get_json()
    setting = next(
        item for item in updated["employee_settings"] if item["employee_id"] == employee["id"]
    )
    following_setting = next(
        item
        for item in updated["employee_settings"]
        if item["employee_id"] == following_employee["id"]
    )
    assert updated["default_holiday_target_units"] == 22
    assert setting["holiday_target_units"] == 20
    assert setting["paid_leave_target_units"] == 2
    assert following_setting["holiday_target_units"] == 22
    assert following_setting["holiday_overridden"] is False

    added_later = client.post(
        "/api/employees",
        json={
            "name": "期間作成後追加",
            "employment_type": "PART_TIME",
            "primary_floor": "COMMON",
        },
    ).get_json()
    latest = client.get(f"/api/periods/{period['id']}").get_json()
    added_setting = next(
        item
        for item in latest["employee_settings"]
        if item["employee_id"] == added_later["id"]
    )
    assert added_setting["holiday_target_units"] == 22
    assert added_setting["holiday_overridden"] is False


def test_diagnosis_previews_missing_period_employee_settings_without_saving(
    app, client
) -> None:
    from sqlalchemy import delete, select

    from shift_planner.db import get_session
    from shift_planner.models import Employee, PeriodEmployeeSetting

    employee = client.post(
        "/api/employees",
        json={
            "name": "設定補完生成",
            "employment_type": "FULL_TIME",
            "primary_floor": "COMMON",
        },
    ).get_json()
    period = client.post(
        "/api/periods",
        json={"year": 2026, "month": 9, "default_holiday_target_units": 18},
    ).get_json()
    with app.app_context():
        session = get_session()
        session.execute(
            delete(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period["id"],
                PeriodEmployeeSetting.employee_id == employee["id"],
            )
        )
        session.commit()

    diagnosed = client.post(f"/api/periods/{period['id']}/diagnose")

    assert diagnosed.status_code == 200
    assert "公休・有休設定が未入力" not in str(diagnosed.get_json())
    assert diagnosed.get_json()["adjustments_preview_only"] is True
    with app.app_context():
        setting = get_session().scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period["id"],
                PeriodEmployeeSetting.employee_id == employee["id"],
            )
        )
    assert setting is None


def test_employee_batch_backfills_missing_settings_for_existing_active_employee(
    app, client
) -> None:
    from sqlalchemy import delete, select

    from shift_planner.db import get_session
    from shift_planner.models import Employee, PeriodEmployeeSetting

    employee = client.post(
        "/api/employees",
        json={
            "name": "一括保存補完",
            "employment_type": "FULL_TIME",
            "primary_floor": "COMMON",
        },
    ).get_json()
    period = client.post(
        "/api/periods",
        json={"year": 2026, "month": 10, "default_holiday_target_units": 16},
    ).get_json()
    with app.app_context():
        session = get_session()
        session.execute(
            delete(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period["id"],
                PeriodEmployeeSetting.employee_id == employee["id"],
            )
        )
        session.commit()

    updated = {**employee, "active": True}
    response = client.put("/api/employees/batch", json={"items": [updated], "delete_ids": []})

    assert response.status_code == 200
    with app.app_context():
        setting = get_session().scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period["id"],
                PeriodEmployeeSetting.employee_id == employee["id"],
            )
        )
    assert setting is not None
    assert setting.holiday_target_units == 16


def test_night_flags_are_employee_fields(client) -> None:
    response = client.post(
        "/api/employees",
        json={
            "name": "夜勤権限検証",
            "employment_type": "FULL_TIME",
            "primary_floor": "3F",
            "night_min": 0,
            "night_target": 4,
            "night_max": 5,
            "can_work_night": True,
            "can_be_night_leader": True,
        },
    )
    assert response.status_code == 201
    employee = response.get_json()
    assert employee["can_work_night"] is True
    assert employee["can_be_night_leader"] is True
    assert employee["excluded_from_staffing_count"] is False
    assert employee["ignore_holiday_target"] is False
    assert employee["can_auto_half_day"] is True

    update_payload = {
        key: value
        for key, value in employee.items()
        if key
        in {
            "code",
            "name",
            "employment_type",
            "primary_floor",
            "active",
            "display_order",
            "hired_on",
            "retired_on",
            "max_consecutive_days",
            "night_min",
            "night_target",
            "night_max",
            "can_work_night",
            "can_be_night_leader",
            "can_after_night_work",
            "can_extra_early",
            "extra_early_max",
            "can_auto_half_day",
            "can_cross_floor_support",
            "excluded_from_staffing_count",
            "ignore_holiday_target",
            "default_holiday_target_units",
            "default_paid_leave_target_units",
        }
    }
    disabled = client.put(
        f"/api/employees/{employee['id']}",
        json={
            **update_payload,
            "night_min": 0,
            "night_target": 0,
            "night_max": 0,
            "can_work_night": False,
            "can_be_night_leader": False,
            "can_auto_half_day": False,
            "excluded_from_staffing_count": True,
            "ignore_holiday_target": True,
        },
    )
    assert disabled.status_code == 200
    disabled_payload = disabled.get_json()
    assert disabled_payload["can_work_night"] is False
    assert disabled_payload["can_be_night_leader"] is False
    assert disabled_payload["can_auto_half_day"] is False
    assert disabled_payload["excluded_from_staffing_count"] is True
    assert disabled_payload["ignore_holiday_target"] is True


def test_extra_early_max_zero_is_normalized_to_one(app) -> None:
    from shift_planner.db import get_session
    from shift_planner.domain import EmploymentType, Floor
    from shift_planner.models import Employee
    from shift_planner.services.employees import normalize_extra_early_max_defaults

    with app.app_context():
        session = get_session()
        employee = Employee(
            code="E_EXTRA_DEFAULT",
            name="バイト早出最大検証",
            employment_type=EmploymentType.FULL_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
            can_extra_early=False,
            extra_early_max=0,
        )
        session.add(employee)
        session.commit()

        assert normalize_extra_early_max_defaults(session) == 1
        session.refresh(employee)
        assert employee.extra_early_max == 1


def test_generated_employee_cannot_be_deleted(client, simple_period: str) -> None:
    generated = client.post(f"/api/periods/{simple_period}/generate")
    assert generated.status_code == 201
    employee = next(
        item for item in client.get("/api/employees").get_json() if item["code"] == "E01"
    )
    deleted = client.delete(f"/api/employees/{employee['id']}")
    assert deleted.status_code == 409


def test_generation_job_reports_progress_and_success(
    client, app, simple_period: str, monkeypatch
) -> None:
    import time

    from shift_planner.services import generation_jobs

    generation_jobs.clear_generation_jobs_for_tests()

    def fake_generate_schedule(
        period_id: str,
        *,
        time_limit_seconds: int = 300,
        progress_callback=None,
        **kwargs: object,
    ) -> dict:
        assert period_id == simple_period
        assert time_limit_seconds > 0
        assert kwargs["solver_worker_count"] == app.config["APP_CONFIG"].solver_worker_count
        if progress_callback:
            progress_callback(
                {
                    "event": "search",
                    "phase": 4,
                    "time_budget_seconds": 1,
                    "optimize": True,
                }
            )
        return {
            "status": "SUCCESS",
            "version": {
                "id": "generated-version",
                "version_number": 1,
                "status": "DRAFT",
                "solver_status": "SUCCESS",
            },
            "performance": {
                "model_build_seconds": 1.25,
                "solver_seconds": 2.5,
                "save_validate_seconds": 0.75,
                "variable_count": 123,
                "worker_count": 4,
                "phase": 4,
            },
        }

    monkeypatch.setattr(generation_jobs, "generate_schedule", fake_generate_schedule)

    started = client.post(f"/api/periods/{simple_period}/generate-jobs")

    assert started.status_code == 202
    payload = started.get_json()
    assert payload["job_id"]
    assert payload["status"] in {"queued", "running", "succeeded"}

    current = payload
    for _ in range(20):
        response = client.get(f"/api/generation-jobs/{payload['job_id']}")
        assert response.status_code == 200
        current = response.get_json()
        if current["status"] == "succeeded":
            break
        time.sleep(0.05)

    assert current["status"] == "succeeded"
    assert current["progress_percent"] == 100
    assert current["version"]["id"] == "generated-version"
    assert current["performance"]["worker_count"] == 4
    assert current["performance"]["solver_seconds"] == 2.5


def test_generation_job_unknown_id_returns_404(client) -> None:
    response = client.get("/api/generation-jobs/not-found")

    assert response.status_code == 404


def test_generation_job_exception_is_not_duplicated(
    client, simple_period: str, monkeypatch
) -> None:
    import time

    from shift_planner.services import generation_jobs

    generation_jobs.clear_generation_jobs_for_tests()

    def fail_generation(*_args, **_kwargs):
        raise RuntimeError("solver exploded")

    monkeypatch.setattr(generation_jobs, "generate_schedule", fail_generation)
    started = client.post(f"/api/periods/{simple_period}/generate-jobs")
    assert started.status_code == 202
    job_id = started.get_json()["job_id"]

    current = {}
    for _ in range(20):
        current = client.get(f"/api/generation-jobs/{job_id}").get_json()
        if current["status"] == "failed":
            break
        time.sleep(0.05)

    assert current["status"] == "failed"
    assert current["message"] == "生成ジョブでエラーが発生しました。"
    assert current["errors"] == ["RuntimeError: solver exploded"]


def test_generation_job_history_is_bounded() -> None:
    from shift_planner.services import generation_jobs

    generation_jobs.clear_generation_jobs_for_tests()
    for index in range(generation_jobs.MAX_RETAINED_COMPLETED_JOBS + 5):
        job = generation_jobs.GenerationJob(
            id=f"completed-{index}",
            period_id=f"period-{index}",
            max_seconds=1,
        )
        generation_jobs._jobs[job.id] = job
        generation_jobs._finish_success(job, {"version": {"id": job.id}})

    assert len(generation_jobs._jobs) == generation_jobs.MAX_RETAINED_COMPLETED_JOBS


def test_employee_restrictions_and_part_weekly_defaults_round_trip(client, app) -> None:
    bootstrap = client.get("/api/bootstrap").get_json()
    day = next(item for item in bootstrap["shift_types"] if item["code"] == "3_DAY")
    early = next(item for item in bootstrap["shift_types"] if item["code"] == "FREE_EARLY")
    night = next(item for item in bootstrap["shift_types"] if item["code"] == "3_NIGHT")
    employee_response = client.post(
        "/api/employees",
        json={
            "code": "E98",
            "name": "能力検証職員",
            "employment_type": "FULL_TIME",
            "primary_floor": "3F",
            "night_min": 0,
            "night_target": 0,
            "night_max": 0,
        },
    )
    employee_id = employee_response.get_json()["id"]
    initial_summary = next(
        item
        for item in client.get("/api/employees/setting-summaries").get_json()
        if item["employee_id"] == employee_id
    )
    assert initial_summary == {
        "employee_id": employee_id,
        "has_restrictions": False,
        "has_weekday_defaults": False,
    }
    payload = {
        "shift_bans": [day["id"]],
        "allowed_shift_types": [early["id"]],
        "category_bans": ["LATE"],
        "sequence_bans": [
            {
                "preceding_shift_type_id": day["id"],
                "following_shift_type_id": night["id"],
            },
            {"preceding_category": "NIGHT", "following_category": "EARLY"},
            {"preceding_category": "NIGHT", "following_shift_type_id": early["id"]},
        ],
        "weekday_bans": [
            {"nth": 0, "weekday": 0, "shift_type_id": day["id"]},
            {"nth": 0, "weekday": 1, "category": "DAY"},
        ],
    }

    response = client.put(f"/api/employees/{employee_id}/restrictions", json=payload)
    assert response.status_code == 200
    listed = client.get(f"/api/employees/{employee_id}/restrictions")
    assert listed.status_code == 200
    assert listed.get_json() == payload

    defaults = {
        "items": [
            {"weekday": 0, "request_type": "SHIFT", "shift_type_id": day["id"]},
            {"weekday": 1, "request_type": "OFF", "shift_type_id": None},
            {"weekday": 2, "request_type": "PAID_LEAVE", "shift_type_id": None},
        ],
        "nth_items": [
            {"nth": 2, "weekday": 4, "request_type": "OFF", "shift_type_id": None}
        ],
    }
    saved_defaults = client.put(
        f"/api/employees/{employee_id}/part-weekly-defaults",
        json=defaults,
    )
    assert saved_defaults.status_code == 200
    assert client.get(f"/api/employees/{employee_id}/part-weekly-defaults").get_json() == {
        "items": [
            {"weekday": 0, "request_type": "SHIFT", "shift_type_id": day["id"]},
            {"weekday": 1, "request_type": "OFF", "shift_type_id": None},
            {"weekday": 2, "request_type": "PAID_LEAVE", "shift_type_id": None},
        ],
        "nth_items": [
            {"nth": 2, "weekday": 4, "request_type": "OFF", "shift_type_id": None}
        ],
    }
    saved_summary = next(
        item
        for item in client.get("/api/employees/setting-summaries").get_json()
        if item["employee_id"] == employee_id
    )
    assert saved_summary == {
        "employee_id": employee_id,
        "has_restrictions": True,
        "has_weekday_defaults": True,
    }
    blank_defaults = client.put(
        f"/api/employees/{employee_id}/part-weekly-defaults",
        json={
            "items": [
                {"weekday": weekday, "request_type": None, "shift_type_id": None}
                for weekday in range(7)
            ],
            "nth_items": [
                {"nth": 1, "weekday": 0, "request_type": None, "shift_type_id": None}
            ],
        },
    )
    assert blank_defaults.status_code == 200
    blank_summary = next(
        item
        for item in client.get("/api/employees/setting-summaries").get_json()
        if item["employee_id"] == employee_id
    )
    assert blank_summary == {
        "employee_id": employee_id,
        "has_restrictions": True,
        "has_weekday_defaults": True,
    }
    rejected_defaults = client.put(
        f"/api/employees/{employee_id}/part-weekly-defaults",
        json={"items": [], "nth_items": [{"nth": 6, "weekday": 0, "request_type": None}]},
    )
    assert rejected_defaults.status_code == 400
    assert client.get(f"/api/employees/{employee_id}/part-weekly-defaults").get_json() == {
        "items": [
            {"weekday": weekday, "request_type": None, "shift_type_id": None}
            for weekday in range(7)
        ],
        "nth_items": [
            {"nth": 1, "weekday": 0, "request_type": None, "shift_type_id": None}
        ],
    }


def test_allowed_shift_types_are_weekday_defaults_not_restrictions(client) -> None:
    bootstrap = client.get("/api/bootstrap").get_json()
    early = next(item for item in bootstrap["shift_types"] if item["code"] == "FREE_EARLY")
    employee = client.post(
        "/api/employees",
        json={
            "code": "E97",
            "name": "勤務種既定職員",
            "employment_type": "FULL_TIME",
            "primary_floor": "3F",
            "night_min": 0,
            "night_target": 0,
            "night_max": 0,
        },
    ).get_json()

    response = client.put(
        f"/api/employees/{employee['id']}/restrictions",
        json={
            "shift_bans": [],
            "allowed_shift_types": [early["id"]],
            "category_bans": [],
            "sequence_bans": [],
            "weekday_bans": [],
        },
    )

    assert response.status_code == 200
    summary = next(
        item
        for item in client.get("/api/employees/setting-summaries").get_json()
        if item["employee_id"] == employee["id"]
    )
    assert summary == {
        "employee_id": employee["id"],
        "has_restrictions": False,
        "has_weekday_defaults": True,
    }


def test_part_weekly_defaults_are_applied_when_period_is_created(client) -> None:
    shifts = client.get("/api/shift-types").get_json()
    day = next(item for item in shifts if item["code"] == "3_DAY")
    employee = client.post(
        "/api/employees",
        json={
            "code": "P98",
            "name": "曜日既定パート",
            "employment_type": "PART_TIME",
            "primary_floor": "3F",
        },
    ).get_json()
    saved = client.put(
        f"/api/employees/{employee['id']}/part-weekly-defaults",
        json={
            "items": [
                {"weekday": 0, "request_type": "SHIFT", "shift_type_id": day["id"]},
                {"weekday": 1, "request_type": "OFF", "shift_type_id": None},
            ],
            "nth_items": [
                {"nth": 3, "weekday": 0, "request_type": "OFF", "shift_type_id": None},
                {"nth": 4, "weekday": 0, "request_type": None, "shift_type_id": None},
            ],
        },
    )
    assert saved.status_code == 200

    period = client.post(
        "/api/periods",
        json={"year": 2026, "month": 7, "default_holiday_target_units": 18},
    ).get_json()
    detail = client.get(f"/api/periods/{period['id']}").get_json()
    requests = [
        item for item in detail["requests"] if item["employee_id"] == employee["id"]
    ]

    assert any(
        item["target_date"] == "2026-08-03"
        and item["request_type"] == "SHIFT"
        and item["shift_type_id"] == day["id"]
        for item in requests
    )
    assert any(
        item["target_date"] == "2026-07-20" and item["request_type"] == "OFF"
        for item in requests
    )
    assert not any(item["target_date"] == "2026-07-27" for item in requests)
    assert any(
        item["target_date"] == "2026-07-21" and item["request_type"] == "OFF"
        for item in requests
    )
    part_defaults = [
        item
        for item in detail["part_weekly_defaults"]
        if item["employee_id"] == employee["id"]
    ]
    assert {
        (item["weekday"], item["request_type"], item["shift_type_id"])
        for item in part_defaults
    } == {
        (0, "SHIFT", day["id"]),
        (1, "OFF", None),
    }
    part_nth_defaults = [
        item
        for item in detail["part_nth_weekday_defaults"]
        if item["employee_id"] == employee["id"]
    ]
    assert {
        (item["nth"], item["weekday"], item["request_type"], item["shift_type_id"])
        for item in part_nth_defaults
    } == {
        (3, 0, "OFF", None),
        (4, 0, None, None),
    }


def test_request_save_preserves_part_default_source_and_marks_changes_ui(
    app, client
) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.models import PeriodEmployeeSetting, ShiftRequest

    shifts = client.get("/api/shift-types").get_json()
    part_3 = next(
        item for item in shifts if item["code"] in {"3_PART", "SHIFT_PART_3"}
    )
    employee = client.post(
        "/api/employees",
        json={
            "code": "P96",
            "name": "3階パート希望変更",
            "employment_type": "PART_TIME",
            "primary_floor": "3F",
        },
    ).get_json()
    client.put(
        f"/api/employees/{employee['id']}/part-weekly-defaults",
        json={
            "items": [
                {"weekday": 0, "request_type": "SHIFT", "shift_type_id": part_3["id"]}
            ]
        },
    )
    period = client.post(
        "/api/periods",
        json={"year": 2026, "month": 7, "default_holiday_target_units": 18},
    ).get_json()

    off_dates = [
        "2026-07-21",
        "2026-07-22",
        "2026-07-23",
        "2026-07-24",
        "2026-07-25",
        "2026-07-26",
        "2026-07-27",
        "2026-07-28",
        "2026-07-29",
        "2026-07-30",
    ]
    saved = client.put(
        f"/api/periods/{period['id']}/requests",
        json=[
            {
                "employee_id": employee["id"],
                "target_date": "2026-07-20",
                "request_type": "SHIFT",
                "shift_type_id": part_3["id"],
                "note": None,
            },
            *[
                {
                    "employee_id": employee["id"],
                    "target_date": target_date,
                    "request_type": "OFF",
                    "shift_type_id": None,
                    "note": None,
                }
                for target_date in off_dates
            ],
        ],
    )
    assert saved.status_code == 200
    saved_payload = saved.get_json()
    assert saved_payload["holiday_adjustments"] == []

    with app.app_context():
        session = get_session()
        rows = {
            item.target_date: item
            for item in session.scalars(
                select(ShiftRequest).where(
                    ShiftRequest.period_id == period["id"],
                    ShiftRequest.employee_id == employee["id"],
                )
            )
        }
        assert rows[date(2026, 7, 20)].source == "PART_DEFAULT"
        assert rows[date(2026, 7, 27)].source == "UI"
        assert rows[date(2026, 7, 27)].request_type.value == "OFF"
        setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period["id"],
                PeriodEmployeeSetting.employee_id == employee["id"],
            )
        )
        assert setting is not None
        assert setting.holiday_target_units == 18
        assert setting.holiday_overridden is False

    removed = client.put(
        f"/api/periods/{period['id']}/requests",
        json=[
            {
                "employee_id": employee["id"],
                "target_date": "2026-07-20",
                "request_type": "SHIFT",
                "shift_type_id": part_3["id"],
                "note": None,
            },
        ],
    )
    assert removed.status_code == 200
    assert removed.get_json()["holiday_adjustments"] == []
    with app.app_context():
        session = get_session()
        setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period["id"],
                PeriodEmployeeSetting.employee_id == employee["id"],
            )
        )
        assert setting is not None
        assert setting.holiday_target_units == 18


def test_request_save_adjusts_paid_leave_target_upward(app, client) -> None:
    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.models import Employee, PeriodEmployeeSetting

    employee = client.post(
        "/api/employees",
        json={
            "code": "E98",
            "name": "Paid Target",
            "employment_type": "FULL_TIME",
            "primary_floor": "COMMON",
        },
    ).get_json()
    period = client.post(
        "/api/periods",
        json={"year": 2026, "month": 8, "default_holiday_target_units": 18},
    ).get_json()
    shifts = client.get("/api/shift-types").get_json()
    early_paid = next(item for item in shifts if item["code"] == "EARLY_PAID")

    saved = client.put(
        f"/api/periods/{period['id']}/requests",
        json=[
            {
                "employee_id": employee["id"],
                "target_date": "2026-08-17",
                "request_type": "PAID_LEAVE",
                "shift_type_id": None,
                "note": None,
            },
            {
                "employee_id": employee["id"],
                "target_date": "2026-08-18",
                "request_type": "SHIFT",
                "shift_type_id": early_paid["id"],
                "note": None,
            },
        ],
    )
    assert saved.status_code == 200
    payload = saved.get_json()
    assert payload["paid_leave_adjustments"][0]["employee_id"] == employee["id"]
    assert payload["paid_leave_adjustments"][0]["to_units"] == 3
    assert "職員別有休を1.5日に補正しました" in payload["paid_leave_adjustment_message"]

    with app.app_context():
        session = get_session()
        employee_row = session.scalar(select(Employee).where(Employee.id == employee["id"]))
        assert employee_row is not None
        assert employee_row.default_paid_leave_target_units == 0
        setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period["id"],
                PeriodEmployeeSetting.employee_id == employee["id"],
            )
        )
        assert setting is not None
        assert setting.paid_leave_target_units == 3

    removed = client.put(f"/api/periods/{period['id']}/requests", json=[])
    assert removed.status_code == 200
    assert removed.get_json()["paid_leave_adjustments"] == []
    with app.app_context():
        session = get_session()
        setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period["id"],
                PeriodEmployeeSetting.employee_id == employee["id"],
            )
        )
        assert setting is not None
        assert setting.paid_leave_target_units == 3


def test_part_weekly_default_part_shifts_derive_relief_late_patterns(
    app, client
) -> None:
    shifts = client.get("/api/shift-types").get_json()
    part_3 = next(
        item for item in shifts if item["code"] in {"3_PART", "SHIFT_PART_3"}
    )
    part_4 = next(
        item for item in shifts if item["code"] in {"4_PART", "SHIFT_PART_4"}
    )
    relief_3 = next(item for item in shifts if item["code"] == "3_RELIEF_LATE")
    relief_4 = next(item for item in shifts if item["code"] == "4_RELIEF_LATE")
    employee_3 = client.post(
        "/api/employees",
        json={
            "code": "P94",
            "name": "3階パート",
            "employment_type": "PART_TIME",
            "primary_floor": "3F",
        },
    ).get_json()
    employee_4 = client.post(
        "/api/employees",
        json={
            "code": "P95",
            "name": "4階パート",
            "employment_type": "PART_TIME",
            "primary_floor": "4F",
        },
    ).get_json()
    client.put(
        f"/api/employees/{employee_3['id']}/part-weekly-defaults",
        json={
            "items": [
                {"weekday": 0, "request_type": "SHIFT", "shift_type_id": part_3["id"]}
            ]
        },
    )
    client.put(
        f"/api/employees/{employee_4['id']}/part-weekly-defaults",
        json={
            "items": [
                {"weekday": 0, "request_type": "SHIFT", "shift_type_id": part_4["id"]}
            ]
        },
    )
    period = client.post(
        "/api/periods",
        json={"year": 2026, "month": 7, "default_holiday_target_units": 18},
    ).get_json()

    with app.app_context():
        from shift_planner.db import get_session
        from shift_planner.services.scheduling_context import load_context

        context = load_context(get_session(), period["id"])
        pattern_3 = context.part_patterns[(employee_3["id"], 0)]
        pattern_4 = context.part_patterns[(employee_4["id"], 0)]
        assert pattern_3.shift_type_id == part_3["id"]
        assert pattern_3.replacement_shift_type_id == relief_3["id"]
        assert pattern_3.source == "WEEKLY_DEFAULT"
        assert pattern_4.shift_type_id == part_4["id"]
        assert pattern_4.replacement_shift_type_id == relief_4["id"]
        assert pattern_4.source == "WEEKLY_DEFAULT"


def test_period_creation_ignores_part_fixed_rest_holiday_target(client) -> None:
    employee = client.post(
        "/api/employees",
        json={
            "code": "P99",
            "name": "Fixed Rest Part",
            "employment_type": "PART_TIME",
            "primary_floor": "COMMON",
        },
    ).get_json()
    saved = client.put(
        f"/api/employees/{employee['id']}/part-weekly-defaults",
        json={
            "items": [
                {"weekday": weekday, "request_type": "OFF", "shift_type_id": None}
                for weekday in range(7)
            ]
        },
    )
    assert saved.status_code == 200

    created = client.post(
        "/api/periods",
        json={"year": 2026, "month": 10, "default_holiday_target_units": 18},
    )
    assert created.status_code == 201
    period = created.get_json()
    assert period["holiday_adjustments"] == []

    detail = client.get(f"/api/periods/{period['id']}").get_json()
    setting = next(
        item
        for item in detail["employee_settings"]
        if item["employee_id"] == employee["id"]
    )
    assert setting["holiday_target_units"] == 18
    assert setting["holiday_overridden"] is False


def test_generate_and_diagnose_ignore_part_fixed_rest_holiday_target(client) -> None:
    employee = client.post(
        "/api/employees",
        json={
            "code": "P97",
            "name": "Precheck Part",
            "employment_type": "PART_TIME",
            "primary_floor": "COMMON",
        },
    ).get_json()
    client.put(
        f"/api/employees/{employee['id']}/part-weekly-defaults",
        json={
            "items": [
                {"weekday": weekday, "request_type": "OFF", "shift_type_id": None}
                for weekday in range(7)
            ]
        },
    )
    period = client.post(
        "/api/periods",
        json={"year": 2026, "month": 11, "default_holiday_target_units": 18},
    ).get_json()
    lowered = client.put(
        f"/api/periods/{period['id']}/employee-settings",
        json=[
            {
                "employee_id": employee["id"],
                "holiday_target_units": 18,
                "paid_leave_target_units": 0,
                "max_consecutive_days_override": None,
                "holiday_overridden": True,
            }
        ],
    )
    assert lowered.status_code == 200

    diagnosed = client.post(f"/api/periods/{period['id']}/diagnose")
    assert diagnosed.status_code == 200
    diagnosed_payload = diagnosed.get_json()
    assert diagnosed_payload["holiday_adjustments"] == []
    assert all(
        item["code"] != "FIXED_HOLIDAY_EXCEEDS_TARGET"
        for item in diagnosed_payload.get("precheck_issues", [])
    )

    lowered_again = client.put(
        f"/api/periods/{period['id']}/employee-settings",
        json=[
            {
                "employee_id": employee["id"],
                "holiday_target_units": 18,
                "paid_leave_target_units": 0,
                "max_consecutive_days_override": None,
                "holiday_overridden": True,
            }
        ],
    )
    assert lowered_again.status_code == 200

    generated = client.post(f"/api/periods/{period['id']}/generate")
    generated_payload = generated.get_json()
    assert generated_payload["holiday_adjustments"] == []
    assert all(
        item["code"] != "FIXED_HOLIDAY_EXCEEDS_TARGET"
        for item in generated_payload.get("precheck_issues", [])
    )


def test_initial_settings_restore_replaces_existing_self_referencing_shifts(
    app, simple_period: str
) -> None:
    from datetime import date

    from sqlalchemy import func, select

    from shift_planner.db import get_session
    from shift_planner.domain import (
        AssignmentSource,
        EmploymentType,
        Floor,
        ShiftCategory,
        SolverStatus,
        VersionStatus,
    )
    from shift_planner.models import (
        Assignment,
        Employee,
        EmployeeShiftCapability,
        SchedulePeriod,
        ScheduleVersion,
        ScheduleWarning,
        ShiftType,
        StaffingRule,
    )
    from shift_planner.services.initial_settings import (
        ParsedInitialSettings,
        apply_initial_settings,
    )

    parsed = ParsedInitialSettings(
        employees=[
            {
                "id": "EMP_INITIAL",
                "code": "EMP_INITIAL",
                "name": "Initial Employee",
                "employment_type": EmploymentType.FULL_TIME,
                "primary_floor": Floor.FLOOR_3,
                "active": True,
                "display_order": 10,
                "night_min": 0,
                "night_target": 0,
                "night_max": 0,
                "can_work_night": False,
                "can_be_night_leader": False,
                "can_after_night_work": False,
                "can_extra_early": False,
                "extra_early_max": 0,
                "can_cross_floor_support": False,
                "default_holiday_target_units": 0,
                "default_paid_leave_target_units": 0,
            }
        ],
        shifts=[
            {
                "code": "SHIFT_REST",
                "name": "Rest",
                "symbol": "R",
                "floor": Floor.NONE,
                "category": ShiftCategory.REST,
                "active": True,
                "display_order": 10,
                "holiday_units": 2,
                "paid_leave_units": 0,
                "counts_as_work_day": False,
                "counts_toward_staffing": False,
                "requires_one_staffing": False,
                "is_night_leader": False,
                "color_class": "shift-rest",
            },
            {
                "code": "SHIFT_DAY",
                "name": "Day",
                "symbol": "D",
                "floor": Floor.FLOOR_3,
                "category": ShiftCategory.DAY,
                "active": True,
                "display_order": 20,
                "holiday_units": 0,
                "paid_leave_units": 0,
                "counts_as_work_day": True,
                "counts_toward_staffing": True,
                "requires_one_staffing": True,
                "is_night_leader": False,
                "color_class": "shift-day",
            },
        ],
        shift_bans=[],
        weekday_bans=[],
        sequence_bans=[],
        part_defaults=[],
    )

    with app.app_context():
        session = get_session()
        existing_employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        existing_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert existing_employee is not None
        assert existing_shift is not None
        assert any(
            shift.staffing_credit_shift_id
            or shift.successor_day1_id
            or shift.successor_day2_id
            for shift in session.scalars(select(ShiftType)).all()
        )
        version = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="initial-settings-test",
        )
        session.add(version)
        session.flush()
        session.add_all(
            [
                Assignment(
                    version_id=version.id,
                    employee_id=existing_employee.id,
                    target_date=date(2026, 7, 16),
                    shift_type_id=existing_shift.id,
                    symbol_snapshot=existing_shift.symbol,
                    source=AssignmentSource.GENERATED,
                ),
                ScheduleWarning(
                    version_id=version.id,
                    code="INITIAL_SETTINGS_TEST",
                    message="test",
                ),
                EmployeeShiftCapability(
                    employee_id=existing_employee.id,
                    shift_type_id=existing_shift.id,
                ),
            ]
        )
        session.commit()

        backup_path = apply_initial_settings(
            session,
            parsed,
            backup_reason="before-initial-settings-test",
        )

        assert backup_path.exists()
        assert session.scalar(select(func.count(Employee.id))) == 1
        assert session.scalar(select(func.count(ShiftType.id))) == 6
        restored_extra_early = session.scalar(
            select(ShiftType).where(ShiftType.code == "SHIFT_EXTRA_EARLY")
        )
        assert restored_extra_early is not None
        assert restored_extra_early.symbol == "バ早"
        absence = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert absence is not None
        assert absence.category == ShiftCategory.ABSENCE
        assert absence.counts_as_work_day is False
        assert absence.counts_toward_staffing is False
        assert absence.holiday_units == 0
        assert absence.paid_leave_units == 0
        assert session.scalar(select(func.count(SchedulePeriod.id))) == 0
        assert session.scalar(select(func.count(StaffingRule.id))) == 0
        restored = session.scalar(select(Employee).where(Employee.id == "EMP_INITIAL"))
        assert restored is not None
        assert restored.code == "E0001"
        assert restored.extra_early_max == 1


def test_initial_settings_adds_leader_post_night_successor(app) -> None:
    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import EmploymentType, Floor, ShiftCategory
    from shift_planner.models import Employee, ShiftType
    from shift_planner.services.initial_settings import (
        ParsedInitialSettings,
        apply_initial_settings,
    )

    parsed = ParsedInitialSettings(
        employees=[
            {
                "id": "EMP_LEADER",
                "code": "EMP_LEADER",
                "name": "Leader Employee",
                "employment_type": EmploymentType.FULL_TIME,
                "primary_floor": Floor.COMMON,
                "active": True,
                "display_order": 10,
                "night_min": 0,
                "night_target": 0,
                "night_max": 0,
                "can_work_night": True,
                "can_be_night_leader": True,
                "can_after_night_work": False,
                "can_extra_early": False,
                "extra_early_max": 0,
                "can_cross_floor_support": False,
                "default_holiday_target_units": 0,
                "default_paid_leave_target_units": 0,
            }
        ],
        shifts=[
            {
                "code": "SHIFT_REST",
                "name": "Rest",
                "symbol": "R",
                "floor": Floor.NONE,
                "category": ShiftCategory.REST,
                "active": True,
                "display_order": 10,
                "holiday_units": 2,
                "paid_leave_units": 0,
                "counts_as_work_day": False,
                "counts_toward_staffing": False,
                "requires_one_staffing": False,
                "is_night_leader": False,
                "color_class": "shift-rest",
            },
            {
                "code": "SHIFT_POST_NIGHT",
                "name": "Post night",
                "symbol": "明",
                "floor": Floor.NONE,
                "category": ShiftCategory.POST_NIGHT,
                "active": True,
                "display_order": 20,
                "holiday_units": 0,
                "paid_leave_units": 0,
                "counts_as_work_day": True,
                "counts_toward_staffing": False,
                "requires_one_staffing": False,
                "is_night_leader": False,
                "color_class": "shift-post-night",
            },
            {
                "code": "SHIFT_NIGHT_LEADER",
                "name": "Leader night",
                "symbol": "ヤ",
                "floor": Floor.COMMON,
                "category": ShiftCategory.NIGHT,
                "active": True,
                "display_order": 30,
                "holiday_units": 0,
                "paid_leave_units": 0,
                "counts_as_work_day": True,
                "counts_toward_staffing": True,
                "requires_one_staffing": False,
                "is_night_leader": True,
                "color_class": "shift-night",
            },
        ],
        shift_bans=[],
        weekday_bans=[],
        sequence_bans=[],
        part_defaults=[],
    )

    with app.app_context():
        session = get_session()
        apply_initial_settings(
            session,
            parsed,
            backup_reason="before-leader-post-night-test",
        )

        leader = session.scalar(
            select(ShiftType).where(ShiftType.code == "SHIFT_NIGHT_LEADER")
        )
        leader_post = session.scalar(
            select(ShiftType).where(ShiftType.code == "SHIFT_LEADER_POST_NIGHT")
        )
        restored_employee = session.scalar(select(Employee).where(Employee.id == "EMP_LEADER"))
        assert restored_employee is not None
        assert restored_employee.code == "E0001"
        assert restored_employee.extra_early_max == 1
        assert leader is not None
        assert leader_post is not None
        assert leader_post.symbol == "ア"
        assert leader.successor_day1_id == leader_post.id


def test_employee_batch_is_atomic_and_assigns_codes(client) -> None:
    response = client.put(
        "/api/employees/batch",
        json={
            "items": [
                {
                    "client_id": "new-a",
                    "name": "一括A",
                    "employment_type": "FULL_TIME",
                    "primary_floor": "3F",
                },
                {
                    "client_id": "new-b",
                    "name": "一括B",
                    "employment_type": "PART_TIME",
                    "primary_floor": "4F",
                },
            ],
            "delete_ids": [],
        },
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert [item["code"] for item in payload["created"]] == ["E0001", "E0002"]
    assert [item["display_order"] for item in payload["items"]] == [10, 20]

    ignored_code = client.put(
        "/api/employees/batch",
        json={
            "items": [
                {
                    **payload["items"][0],
                    "code": "USER_VISIBLE_CODE",
                },
                payload["items"][1],
            ],
            "delete_ids": [],
        },
    )
    assert ignored_code.status_code == 200
    assert ignored_code.get_json()["items"][0]["code"] == "E0001"

    failed = client.put(
        "/api/employees/batch",
        json={
            "items": [
                {
                    **payload["items"][0],
                    "name": "更新されてはいけない",
                },
                {
                    "client_id": "invalid",
                    "name": "重複",
                    "employment_type": "FULL_TIME",
                    "primary_floor": "3F",
                    "night_min": 4,
                    "night_target": 3,
                    "night_max": 2,
                },
            ],
            "delete_ids": [],
        },
    )
    assert failed.status_code == 400
    employees = client.get("/api/employees").get_json()
    assert employees[0]["name"] == "一括A"


def test_normalize_employee_codes_preserves_employee_ids(app) -> None:
    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import EmploymentType, Floor
    from shift_planner.models import Employee
    from shift_planner.services.employees import normalize_employee_codes

    with app.app_context():
        session = get_session()
        first = Employee(
            code="P001",
            name="B",
            employment_type=EmploymentType.FULL_TIME,
            primary_floor=Floor.FLOOR_3,
            display_order=20,
        )
        second = Employee(
            code="E021",
            name="A",
            employment_type=EmploymentType.FULL_TIME,
            primary_floor=Floor.FLOOR_3,
            display_order=10,
        )
        session.add_all([first, second])
        session.commit()
        original_ids = {first.name: first.id, second.name: second.id}

        result = normalize_employee_codes(session, create_backup=False)

        assert result["changed"] is True
        employees = session.scalars(
            select(Employee).order_by(Employee.display_order, Employee.name, Employee.id)
        ).all()
        assert [(item.id, item.code) for item in employees] == [
            (original_ids["A"], "E0001"),
            (original_ids["B"], "E0002"),
        ]


def test_shift_and_staffing_batches_validate_references_and_duplicates(client) -> None:
    shifts = client.get("/api/shift-types").get_json()
    free_early = next(item for item in shifts if item["code"] == "FREE_EARLY")
    extra_early = next(item for item in shifts if item["code"] == "SHIFT_EXTRA_EARLY")
    assert free_early["allow_without_staffing_rule"] is True
    assert extra_early["symbol"] == "バ早"
    assert extra_early["holiday_units"] == 2
    assert extra_early["staffing_credit_shift_id"] == free_early["id"]
    assert extra_early["allow_without_staffing_rule"] is False
    shift_batch = client.put(
        "/api/shift-types/batch",
        json={
            "items": [
                {
                    **free_early,
                    "name": "共通早出",
                },
                {
                    "client_id": "new-shift",
                    "code": "NEW_DAY",
                    "name": "新日勤",
                    "symbol": "新",
                    "floor": "COMMON",
                    "category": "DAY",
                    "display_order": 999,
                    "staffing_credit_shift_id": free_early["id"],
                    "allow_without_staffing_rule": True,
                },
            ]
        },
    )
    assert shift_batch.status_code == 200
    updated_shifts = shift_batch.get_json()["items"]
    assert next(item for item in updated_shifts if item["code"] == "FREE_EARLY")[
        "name"
    ] == "共通早出"
    new_shift = next(item for item in updated_shifts if item["code"] == "NEW_DAY")
    assert new_shift["allow_without_staffing_rule"] is True

    duplicate = client.put(
        "/api/staffing-rules/batch",
        json={
            "items": [
                {
                    "client_id": "r1",
                    "name": "標準1",
                    "shift_type_id": new_shift["id"],
                    "scope": "STANDARD",
                    "required_count": 1,
                },
                {
                    "client_id": "r2",
                    "name": "標準2",
                    "shift_type_id": new_shift["id"],
                    "scope": "STANDARD",
                    "required_count": 2,
                },
            ]
        },
    )
    assert duplicate.status_code == 400
    assert client.get("/api/staffing-rules").get_json() == []


def test_employee_restrictions_reject_invalid_shift_without_changing_existing(client) -> None:
    employee = client.post(
        "/api/employees",
        json={
            "name": "能力一括",
            "employment_type": "FULL_TIME",
            "primary_floor": "3F",
        },
    ).get_json()
    shifts = client.get("/api/shift-types").get_json()
    day = next(item for item in shifts if item["code"] == "3_DAY")
    payload = {
        "shift_bans": [day["id"]],
        "allowed_shift_types": [],
        "category_bans": ["EARLY"],
        "sequence_bans": [],
        "weekday_bans": [],
    }
    assert client.put(
        f"/api/employees/{employee['id']}/restrictions", json=payload
    ).status_code == 200

    failed = client.put(
        f"/api/employees/{employee['id']}/restrictions",
        json={
            "shift_bans": ["missing"],
            "allowed_shift_types": [],
            "category_bans": ["DAY"],
            "sequence_bans": [],
            "weekday_bans": [],
        },
    )
    assert failed.status_code == 400
    assert client.get(
        f"/api/employees/{employee['id']}/restrictions"
    ).get_json() == payload

    failed_category = client.put(
        f"/api/employees/{employee['id']}/restrictions",
        json={
            "shift_bans": [],
            "allowed_shift_types": [],
            "category_bans": ["MISSING"],
            "sequence_bans": [],
            "weekday_bans": [],
        },
    )
    assert failed_category.status_code == 400
    assert client.get(
        f"/api/employees/{employee['id']}/restrictions"
    ).get_json() == payload

    failed_allowed_shift = client.put(
        f"/api/employees/{employee['id']}/restrictions",
        json={
            "shift_bans": [],
            "allowed_shift_types": ["missing"],
            "category_bans": [],
            "sequence_bans": [],
            "weekday_bans": [],
        },
    )
    assert failed_allowed_shift.status_code == 400
    assert client.get(
        f"/api/employees/{employee['id']}/restrictions"
    ).get_json() == payload

    failed_ambiguous_weekday = client.put(
        f"/api/employees/{employee['id']}/restrictions",
        json={
            "shift_bans": [],
            "allowed_shift_types": [],
            "category_bans": [],
            "sequence_bans": [],
            "weekday_bans": [
                {
                    "nth": 0,
                    "weekday": 0,
                    "shift_type_id": day["id"],
                    "category": "DAY",
                }
            ],
        },
    )
    assert failed_ambiguous_weekday.status_code == 400
    assert client.get(
        f"/api/employees/{employee['id']}/restrictions"
    ).get_json() == payload


def test_deprecated_capability_apis_return_410_and_bootstrap_omits_capabilities(client) -> None:
    bootstrap = client.get("/api/bootstrap").get_json()
    assert "capabilities" not in bootstrap
    assert client.get("/api/capabilities").status_code == 410
    assert client.put("/api/capabilities/batch", json={"items": []}).status_code == 410


def test_batch_schema_errors_have_cell_coordinates(client) -> None:
    response = client.put(
        "/api/employees/batch",
        json={
            "items": [
                {
                    "name": "",
                    "employment_type": "FULL_TIME",
                    "primary_floor": "3F",
                }
            ]
        },
    )

    assert response.status_code == 400
    detail = response.get_json()["details"][0]
    assert detail["row"] == 1
    assert detail["field"] == "name"
    assert detail["cell"] == "1:name"


def test_finalize_and_local_regenerate(client, simple_period: str) -> None:
    generated = client.post(f"/api/periods/{simple_period}/generate")
    assert generated.status_code == 201
    version_id = generated.get_json()["version"]["id"]

    finalized = client.post(f"/api/versions/{version_id}/finalize")
    assert finalized.status_code == 200
    regenerated = client.post(
        f"/api/versions/{version_id}/local-regenerate",
        json={
            "start_date": "2026-07-16",
            "end_date": "2026-07-18",
            "employee_ids": [],
            "fixed_assignment_ids": [],
        },
    )
    assert regenerated.status_code == 201
    assert regenerated.get_json()["version"]["parent_version_id"] == version_id


def test_multiple_schedule_edits_create_exactly_one_version(
    client, simple_period: str
) -> None:
    generated = client.post(f"/api/periods/{simple_period}/generate")
    assert generated.status_code == 201
    source_id = generated.get_json()["version"]["id"]
    source = client.get(f"/api/versions/{source_id}").get_json()
    assert all(item["is_changed_from_parent"] is False for item in source["assignments"])
    before_versions = len(client.get(f"/api/periods/{simple_period}").get_json()["versions"])
    rest = next(
        item for item in client.get("/api/shift-types").get_json() if item["code"] == "REST"
    )
    targets = [
        item for item in source["assignments"] if item["shift_type_id"] != rest["id"]
    ][:2]
    assert len(targets) == 2

    edited = client.post(
        f"/api/versions/{source_id}/edit",
        json={
            "reason": "複数セル編集",
            "edits": [
                {
                    "employee_id": item["employee_id"],
                    "target_date": item["target_date"],
                    "shift_type_id": rest["id"],
                    "fixed": True,
                }
                for item in targets
            ],
        },
    )

    assert edited.status_code == 201
    after_period = client.get(f"/api/periods/{simple_period}").get_json()
    assert len(after_period["versions"]) == before_versions + 1
    new_version = client.get(
        f"/api/versions/{edited.get_json()['version']['id']}"
    ).get_json()
    edited_cells = {
        (item["employee_id"], item["target_date"]): item
        for item in new_version["assignments"]
    }
    changed_keys = {(target["employee_id"], target["target_date"]) for target in targets}
    for target in targets:
        saved = edited_cells[(target["employee_id"], target["target_date"])]
        assert saved["shift_type_id"] == rest["id"]
        assert saved["is_manual_fixed"] is True
        assert saved["is_changed_from_parent"] is True
    unchanged = next(
        item
        for item in new_version["assignments"]
        if (item["employee_id"], item["target_date"]) not in changed_keys
    )
    assert unchanged["is_changed_from_parent"] is False


def test_absence_chain_keeps_base_change_flag(client, app, simple_period: str) -> None:
    from datetime import date

    from sqlalchemy import select

    from shift_planner.db import get_session
    from shift_planner.domain import AssignmentSource, SolverStatus, VersionStatus
    from shift_planner.models import Assignment, Employee, ScheduleVersion, ShiftType

    with app.app_context():
        session = get_session()
        employees = list(session.scalars(select(Employee).order_by(Employee.code)))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert len(employees) >= 2
        assert day_shift is not None
        assert rest_shift is not None
        assert absence_shift is not None
        target_date = date(2026, 7, 16)
        changed_employee_id = employees[0].id

        base = ScheduleVersion(
            period_id=simple_period,
            version_number=1,
            status=VersionStatus.DRAFT,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-base",
        )
        session.add(base)
        session.flush()
        session.add_all(
            [
                Assignment(
                    version_id=base.id,
                    employee_id=employees[0].id,
                    target_date=target_date,
                    shift_type_id=day_shift.id,
                    symbol_snapshot=day_shift.symbol,
                    source=AssignmentSource.GENERATED,
                ),
                Assignment(
                    version_id=base.id,
                    employee_id=employees[1].id,
                    target_date=target_date,
                    shift_type_id=day_shift.id,
                    symbol_snapshot=day_shift.symbol,
                    source=AssignmentSource.GENERATED,
                ),
            ]
        )
        first_absence = ScheduleVersion(
            period_id=simple_period,
            version_number=2,
            status=VersionStatus.DRAFT,
            parent_version_id=base.id,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-first",
        )
        session.add(first_absence)
        session.flush()
        session.add_all(
            [
                Assignment(
                    version_id=first_absence.id,
                    employee_id=employees[0].id,
                    target_date=target_date,
                    shift_type_id=rest_shift.id,
                    symbol_snapshot=rest_shift.symbol,
                    source=AssignmentSource.GENERATED,
                ),
                Assignment(
                    version_id=first_absence.id,
                    employee_id=employees[1].id,
                    target_date=target_date,
                    shift_type_id=absence_shift.id,
                    symbol_snapshot=absence_shift.symbol,
                    source=AssignmentSource.ABSENCE,
                ),
            ]
        )
        second_absence = ScheduleVersion(
            period_id=simple_period,
            version_number=3,
            status=VersionStatus.DRAFT,
            parent_version_id=first_absence.id,
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            relaxations=[],
            input_fingerprint="absence-second",
        )
        session.add(second_absence)
        session.flush()
        session.add_all(
            [
                Assignment(
                    version_id=second_absence.id,
                    employee_id=employees[0].id,
                    target_date=target_date,
                    shift_type_id=rest_shift.id,
                    symbol_snapshot=rest_shift.symbol,
                    source=AssignmentSource.GENERATED,
                ),
                Assignment(
                    version_id=second_absence.id,
                    employee_id=employees[1].id,
                    target_date=target_date,
                    shift_type_id=absence_shift.id,
                    symbol_snapshot=absence_shift.symbol,
                    source=AssignmentSource.ABSENCE,
                ),
            ]
        )
        session.commit()
        second_id = second_absence.id

    version = client.get(f"/api/versions/{second_id}").get_json()
    changed_cell = next(
        item for item in version["assignments"] if item["employee_id"] == changed_employee_id
    )

    assert changed_cell["is_changed_from_parent"] is False
    assert changed_cell["is_changed_from_absence_base"] is True


def test_infeasible_generation_returns_actionable_message(client) -> None:
    period = client.post(
        "/api/periods",
        json={
            "year": 2026,
            "month": 9,
            "default_holiday_target_units": 18,
            "default_max_consecutive_days": 5,
        },
    ).get_json()

    response = client.post(f"/api/periods/{period['id']}/generate")

    assert response.status_code == 422
    assert response.get_json()["message"]
