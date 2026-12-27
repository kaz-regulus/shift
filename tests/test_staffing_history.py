from sqlalchemy import select

from shift_planner.db import get_session
from shift_planner.domain import RequestType
from shift_planner.models import (
    Employee, ExternalNightLeader, PeriodEmployeeSetting, SchedulePeriod, ShiftRequest,
    ShiftType, StaffingException,
)
from shift_planner.services.solver import generate_schedule
from shift_planner.services.validator import validate_version


def test_disabled_shift_keeps_requests_and_warning_history(app, client, simple_period):
    with app.app_context():
        db = get_session()
        period = db.get(SchedulePeriod, simple_period)
        period.end_date = period.start_date
        shift = db.scalar(select(ShiftType).filter_by(code="3_DAY"))
        for target in db.scalars(select(PeriodEmployeeSetting)):
            target.holiday_target_units = 0
        for employee, source in zip(db.scalars(select(Employee)), ["UI", "EXCEL"], strict=True):
            db.add(ShiftRequest(period_id=period.id, employee_id=employee.id, source=source,
                                target_date=period.start_date, request_type=RequestType.SHIFT,
                                shift_type_id=shift.id))
        exception = StaffingException(period_id=period.id, target_date=period.start_date,
                                      shift_type_id=shift.id, count=None)
        db.add(exception)
        db.commit()
        result = generate_schedule(simple_period, time_limit_seconds=5)
        warning, = result["staffing_warnings"]
        assert (warning["fixed_count"], warning["required_count"]) == (2, 0)
        assert len(warning["employees"]) == 2
        assert "Excel" in warning["message"]
        version = result["version"]["id"]
        assert not validate_version(version)
        path = "/api/versions/" + version
        saved = client.get(path).get_json()
        assert saved["condition_changes"] == []
        assert saved["staffing_warnings"] == [warning]
        db.delete(exception)
        db.commit()
        current = client.get(path).get_json()
        assert current["staffing_warnings"] == [warning]
        assert any("日付別例外" in row["label"] and row["before"] == "無効"
                   for row in current["condition_changes"])
        assert not current["current_rule_errors"]
        updated = generate_schedule(simple_period, time_limit_seconds=5)
        assert updated["staffing_warnings"][0]["excess_count"] == 1


def test_internal_leader_exception_cannot_override_external_leader(app, simple_period):
    with app.app_context():
        db = get_session()
        day = db.get(SchedulePeriod, simple_period).start_date
        leader = db.scalar(select(ShiftType).filter_by(code="NIGHT_LEADER"))
        db.add(ExternalNightLeader(period_id=simple_period, target_date=day, name="外部A"))
        db.add(StaffingException(period_id=simple_period, target_date=day,
                                 shift_type_id=leader.id, count=1))
        db.commit()
        result = generate_schedule(simple_period, time_limit_seconds=5)
        assert "version" not in result
        assert any("外部夜勤リーダー" in msg and str(day) in msg for msg in result["errors"])
