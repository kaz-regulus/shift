from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from flask import Flask

from shift_planner import create_app
from shift_planner.config import AppConfig
from shift_planner.db import dispose_database, get_session
from shift_planner.domain import EmploymentType, Floor, PeriodStatus, RuleScope
from shift_planner.models import (
    Employee,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ShiftType,
    StaffingRule,
)
from shift_planner.services.seed import ensure_default_shift_types


@pytest.fixture()
def app(tmp_path: Path) -> Flask:
    dispose_database()
    config = AppConfig(
        data_dir=tmp_path,
        instance_dir=tmp_path / "instance",
        database_path=tmp_path / "instance" / "shift_planner.db",
        backup_dir=tmp_path / "backups",
        sync_work_dir=tmp_path / "sync-work",
        nas_root=None,
        solver_time_limit_seconds=20,
        diagnostic_time_limit_seconds=20,
    )
    application = create_app(config)
    application.config.update(TESTING=True)
    with application.app_context():
        ensure_default_shift_types()
    yield application
    dispose_database()


@pytest.fixture()
def client(app: Flask):
    return app.test_client()


@pytest.fixture()
def simple_period(app: Flask) -> str:
    with app.app_context():
        session = get_session()
        day_shift = session.query(ShiftType).filter_by(code="3_DAY").one()
        day_shift.requires_one_staffing = True
        employees = [
            Employee(
                code="E01",
                name="職員A",
                employment_type=EmploymentType.FULL_TIME,
                primary_floor=Floor.FLOOR_3,
                night_min=0,
                night_target=0,
                night_max=0,
            ),
            Employee(
                code="E02",
                name="職員B",
                employment_type=EmploymentType.FULL_TIME,
                primary_floor=Floor.FLOOR_3,
                night_min=0,
                night_target=0,
                night_max=0,
            ),
        ]
        session.add_all(employees)
        session.flush()
        period = SchedulePeriod(
            start_date=date(2026, 7, 16),
            end_date=date(2026, 8, 15),
            status=PeriodStatus.DRAFT,
            default_max_consecutive_days=5,
        )
        session.add(period)
        session.flush()
        session.add_all(
            [
                PeriodEmployeeSetting(
                    period_id=period.id,
                    employee_id=employees[0].id,
                    holiday_target_units=30,
                    paid_leave_target_units=0,
                ),
                PeriodEmployeeSetting(
                    period_id=period.id,
                    employee_id=employees[1].id,
                    holiday_target_units=32,
                    paid_leave_target_units=0,
                ),
                StaffingRule(
                    name="3階日勤",
                    shift_type_id=day_shift.id,
                    scope=RuleScope.STANDARD,
                    required_count=1,
                ),
            ]
        )
        session.commit()
        return period.id
