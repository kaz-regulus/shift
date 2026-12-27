from sqlalchemy import event

from shift_planner.db import get_session
from shift_planner.domain import RequestType, RuleScope, ShiftCategory
from shift_planner.models import (
    Employee,
    EmployeeShiftAllowList,
    EmployeeShiftBan,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ShiftRequest,
    ShiftType,
    StaffingGroupRule,
    StaffingGroupRuleMember,
)
from shift_planner.services.employee_checks import employee_checks


def test_unchecked_keeps_individual_results(app, simple_period):
    with app.app_context():
        session = get_session()
        day = session.query(ShiftType).filter_by(code="3_DAY").one()
        employee = session.query(Employee).first()
        for model in (EmployeeShiftAllowList, EmployeeShiftBan):
            session.add(model(employee_id=employee.id, shift_type_id=day.id))
        session.flush()
        assert any(r["code"] == "NO_WORK_CANDIDATE" and r["employee_id"] == employee.id
                   for r in employee_checks(session, None))
        session.query(Employee).update({Employee.active: False})
        session.flush()
        for period in (None, simple_period, "unknown"):
            rows = employee_checks(session, period)
            assert any(r["code"] == "unchecked" and r["severity"] == "notice" for r in rows)
            assert not any(
                r["employee_id"] == employee.id and r["code"] == "NO_WORK_CANDIDATE" for r in rows
            )


def test_missing_settings_does_not_write_or_refresh_caller(app, simple_period):
    with app.app_context():
        session = get_session()
        employee = session.query(Employee).first()
        session.query(PeriodEmployeeSetting).delete()
        session.flush()
        employee.name = "未保存"
        connection = session.connection()
        statements = []
        event.listen(
            connection,
            "before_cursor_execute",
            lambda conn, cursor, sql, *args: statements.append(sql),
        )
        rows = employee_checks(session, simple_period)
        assert any(r["code"] == "unchecked" for r in rows)
        assert all(sql.lstrip().startswith("SELECT") for sql in statements)
        assert employee.name == "未保存" and employee in session.dirty
        assert session.query(PeriodEmployeeSetting).count() == 0


def test_countable_candidates_and_explicit_ban_override(app, simple_period):
    with app.app_context():
        session = get_session()
        a, b = session.query(Employee).order_by(Employee.code).all()
        day = session.query(ShiftType).filter_by(code="3_DAY").one()
        start = session.get(SchedulePeriod, simple_period).start_date
        session.add(EmployeeShiftBan(employee_id=a.id, shift_type_id=day.id))
        session.add(
            ShiftRequest(
                employee_id=a.id,
                period_id=simple_period,
                target_date=start,
                request_type=RequestType.SHIFT,
                shift_type_id=day.id,
                source="UI",
            )
        )
        b.excluded_from_staffing_count = True
        for excluded, level, delta in [(False, "notice", 0), (True, "warning", 1)]:
            a.excluded_from_staffing_count = excluded
            session.flush()
            rows = employee_checks(session, simple_period)
            assert any(
                r["code"] == "REQUEST_BAN_OVERRIDDEN" and r["severity"] == "notice" for r in rows
            )
            (result,) = [
                r
                for r in rows
                if r["subject"] == day.id
                and r["employee_id"] is None
                and r["target_date"] == start.isoformat()
            ]
            assert (result["severity"], result["shortage"]) == (level, delta)
            assert set(result) == {
                "severity",
                "code",
                "field",
                "message",
                "employee_id",
                "subject",
                "target_date",
                "shortage",
            }


def test_group_counts_each_employee_once(app, simple_period):
    with app.app_context():
        session = get_session()
        a, b = session.query(Employee).all()
        b.excluded_from_staffing_count = True
        a.can_cross_floor_support = True
        shifts = session.query(ShiftType).filter(ShiftType.code.in_(["3_DAY", "4_DAY"])).all()
        assert len(shifts) == 2
        group = StaffingGroupRule(
            name="テスト",
            scope=RuleScope.DATE,
            min_count=2,
            target_date=session.get(SchedulePeriod, simple_period).start_date,
            members=[StaffingGroupRuleMember(shift_type_id=s.id) for s in shifts],
        )
        session.add(group)
        session.flush()
        (result,) = [r for r in employee_checks(session, simple_period) if r["subject"] == group.id]
        assert result["shortage"] == 1


def test_night_requests_raise_effective_max(app, simple_period):
    with app.app_context():
        session = get_session()
        period = session.get(SchedulePeriod, simple_period)
        night = (
            session.query(ShiftType)
            .filter_by(category=ShiftCategory.NIGHT, is_night_leader=False)
            .first()
        )
        night.requires_one_staffing = True
        employee = session.query(Employee).first()
        employee.can_work_night = True
        employee.night_max = 1
        for day in [period.start_date, period.end_date]:
            session.add(
                ShiftRequest(
                    employee_id=employee.id,
                    period_id=simple_period,
                    target_date=day,
                    request_type=RequestType.SHIFT,
                    shift_type_id=night.id,
                    source="UI",
                )
            )
        session.flush()
        (result,) = [
            r
            for r in employee_checks(session, simple_period)
            if r["code"] == "NIGHT_MAX_TOTAL_SHORTAGE"
        ]
        assert result["shortage"] == 29
