from datetime import date, timedelta

import pytest
from sqlalchemy import select

from shift_planner.db import get_session
from shift_planner.domain import (
    AssignmentSource,
    EmploymentType,
    Floor,
    RequestType,
    RuleScope,
    SolverStatus,
)
from shift_planner.models import (
    Assignment,
    Employee,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ShiftRequest,
    ShiftType,
    StaffingGroupRule,
    StaffingGroupRuleMember,
)
from shift_planner.services.half_day_policy import auto_half_holiday_limit, can_auto_half_holiday
from shift_planner.services.precheck import auto_half_holiday_candidates, precheck_context
from shift_planner.services.scheduling_context import load_context
from shift_planner.services.solver import generate_schedule, solve_context
from shift_planner.services.validator import validate_assignment_map, validate_version


@pytest.fixture
def recovery_case(app):
    with app.app_context():
        session = get_session()
        shifts = {shift.code: shift for shift in session.scalars(select(ShiftType))}
        employee = Employee(
            code="RECOVERY",
            name="検証職員",
            primary_floor=Floor.FLOOR_3,
            employment_type=EmploymentType.FULL_TIME,
            can_work_night=True,
            can_be_night_leader=True,
            can_after_night_work=False,
            can_auto_half_day=False,
            night_min=0,
            night_target=0,
            night_max=1,
        )
        period = SchedulePeriod(start_date=date(2026, 9, 16), end_date=date(2026, 9, 19))
        session.add_all([employee, period])
        session.flush()
        setting = PeriodEmployeeSetting(
            period_id=period.id,
            employee_id=employee.id,
            holiday_target_units=0,
            paid_leave_target_units=2,
        )
        session.add(setting)
        session.commit()
        yield session, employee, period, setting, shifts


def add_request(
    session, employee, period, target_date, shift=None, request_type=RequestType.SHIFT, source="UI"
):
    item = ShiftRequest(
        period_id=period.id,
        employee_id=employee.id,
        target_date=target_date,
        request_type=request_type,
        shift_type_id=shift.id if shift else None,
        source=source,
    )
    session.add(item)
    return item


@pytest.mark.parametrize("night_code", ["3_NIGHT", "4_NIGHT", "NIGHT_LEADER"])
@pytest.mark.parametrize("paid_request", [None, RequestType.PAID_LEAVE, RequestType.SHIFT])
def test_night_post_paid_leave_generates_and_validates(recovery_case, night_code, paid_request):
    session, employee, period, setting, shifts = recovery_case
    night = shifts[night_code]
    if night_code == "4_NIGHT":
        employee.primary_floor = Floor.FLOOR_4
    session.add(
        StaffingGroupRule(
            name="夜勤",
            scope=RuleScope.DATE,
            target_date=period.start_date,
            min_count=1,
            members=[StaffingGroupRuleMember(shift_type_id=night.id)],
        )
    )
    add_request(session, employee, period, period.start_date, night)
    add_request(session, employee, period, period.end_date, shifts["FREE_EARLY"])
    paid_date = period.start_date + timedelta(days=2)
    if paid_request:
        add_request(
            session,
            employee,
            period,
            paid_date,
            shifts["PAID"] if paid_request == RequestType.SHIFT else None,
            paid_request,
        )
    session.commit()
    assert not precheck_context(load_context(session, period.id))["issues"]

    result = generate_schedule(period.id, time_limit_seconds=5)

    assert "version" in result, result
    assert validate_version(result["version"]["id"]) == []
    assignments = {
        item.target_date: item
        for item in session.scalars(
            select(Assignment).where(Assignment.version_id == result["version"]["id"])
        )
    }
    assert assignments[paid_date].shift_type_id == shifts["PAID"].id
    assert assignments[paid_date].source == (
        AssignmentSource.REQUEST if paid_request else AssignmentSource.GENERATED
    )
    assert assignments[period.end_date].shift_type_id == shifts["FREE_EARLY"].id
    assert not assignments[paid_date].is_after_night_work
    assert sum(item.shift_type.paid_leave_units for item in assignments.values()) == 2
    assert sum(item.shift_type.holiday_units for item in assignments.values()) == 0
    assert setting.paid_leave_target_units == 2


@pytest.mark.parametrize("post_code", ["POST_NIGHT", "LEADER_POST_NIGHT"])
def test_virtual_previous_night_allows_automatic_paid_leave(recovery_case, post_code):
    session, employee, period, _setting, shifts = recovery_case
    add_request(session, employee, period, period.start_date, shifts[post_code])
    add_request(
        session, employee, period, period.start_date + timedelta(days=2), shifts["FREE_EARLY"]
    )
    session.commit()
    result = generate_schedule(period.id, time_limit_seconds=5)
    assert "version" in result, result
    assert validate_version(result["version"]["id"]) == []
    paid = session.scalar(
        select(Assignment).where(
            Assignment.version_id == result["version"]["id"],
            Assignment.target_date == period.start_date + timedelta(days=1),
        )
    )
    assert paid.shift_type_id == shifts["PAID"].id


def test_previous_final_night_two_days_before_start_allows_paid_leave(recovery_case):
    session, employee, period, _setting, shifts = recovery_case
    context = load_context(session, period.id)
    context.has_previous_final_version = True
    for offset, code in [(-2, "3_NIGHT"), (-1, "POST_NIGHT")]:
        previous_date = period.start_date + timedelta(days=offset)
        context.previous_assignments[(employee.id, previous_date)] = Assignment(
            employee_id=employee.id,
            target_date=previous_date,
            shift_type_id=shifts[code].id,
            shift_type=shifts[code],
            symbol_snapshot=shifts[code].symbol,
        )
    for target_date in context.dates[1:]:
        context.fixed_assignments[(employee.id, target_date)] = shifts["FREE_EARLY"].id
    result = solve_context(context, phase=1, time_limit_seconds=5)
    assert result.status in {SolverStatus.SUCCESS, SolverStatus.FEASIBLE_TIMEOUT}
    assert result.assignments[(employee.id, period.start_date)] == shifts["PAID"].id
    assert validate_assignment_map(context, result.assignments)[0] == []
    result.assignments[(employee.id, period.start_date)] = shifts["FREE_EARLY"].id
    assert any(
        "前期間の夜勤2日後" in message
        for message in validate_assignment_map(context, result.assignments)[0]
    )


def test_night_recovery_does_not_create_extra_paid_leave(recovery_case):
    session, employee, period, setting, shifts = recovery_case
    setting.paid_leave_target_units = 0
    add_request(session, employee, period, period.start_date, shifts["POST_NIGHT"])
    session.commit()
    result = generate_schedule(period.id, save=False, time_limit_seconds=5)
    assert result["status"] == SolverStatus.INFEASIBLE.value
    assert setting.paid_leave_target_units == 0


def test_disallowed_work_after_night_remains_a_precheck_error(recovery_case):
    session, employee, period, _setting, shifts = recovery_case
    add_request(session, employee, period, period.start_date, shifts["3_NIGHT"])
    add_request(
        session, employee, period, period.start_date + timedelta(days=2), shifts["FREE_EARLY"], source="WEEKLY_DEFAULT"
    )
    session.commit()
    issues = precheck_context(load_context(session, period.id))["issues"]
    assert any(issue["code"] == "NIGHT_DAY2_REQUEST_CONFLICT" for issue in issues)


@pytest.mark.parametrize("source", ["UI", "EXCEL"])
@pytest.mark.parametrize("code", ["EARLY_REST", "REST_EARLY"])
def test_half_holiday_override_is_period_only_and_requires_parity(recovery_case, source, code):
    session, employee, period, setting, shifts = recovery_case
    setting.holiday_target_units = 2
    setting.paid_leave_target_units = 0
    request = add_request(session, employee, period, period.start_date, shifts[code], source=source)
    session.commit()
    context = load_context(session, period.id)
    assert can_auto_half_holiday(context, employee)
    assert auto_half_holiday_limit(context, employee) == 1
    assert auto_half_holiday_candidates(context, employee)
    assert not employee.can_auto_half_day
    setting.holiday_target_units = 1
    assert auto_half_holiday_limit(context, employee) == 0
    assert auto_half_holiday_candidates(context, employee) == []
    other_period = SchedulePeriod(start_date=date(2026, 10, 16), end_date=date(2026, 11, 15))
    session.add(other_period)
    session.flush()
    session.add(
        PeriodEmployeeSetting(
            period_id=other_period.id,
            employee_id=employee.id,
            holiday_target_units=18,
            paid_leave_target_units=0,
        )
    )
    session.flush()
    assert not can_auto_half_holiday(load_context(session, other_period.id), employee)
    session.delete(request)
    session.flush()
    assert not can_auto_half_holiday(load_context(session, period.id), employee)


@pytest.mark.parametrize("source,code", [("WEEKLY_DEFAULT", "EARLY_REST"), ("UI", "PAID_EARLY")])
def test_defaults_and_half_paid_leave_do_not_enable_auto_half_holiday(recovery_case, source, code):
    session, employee, period, _setting, shifts = recovery_case
    add_request(session, employee, period, period.start_date, shifts[code], source=source)
    session.commit()
    context = load_context(session, period.id)
    assert not can_auto_half_holiday(context, employee)
    assert auto_half_holiday_limit(context, employee) == 0


def test_half_holiday_no_candidate_has_specific_diagnostic(recovery_case):
    session, employee, period, setting, shifts = recovery_case
    setting.holiday_target_units = 2
    add_request(session, employee, period, period.start_date, shifts["EARLY_REST"])
    for offset in range(1, 4):
        add_request(
            session,
            employee,
            period,
            period.start_date + timedelta(days=offset),
            shifts["FREE_EARLY"],
        )
    session.commit()
    issues = precheck_context(load_context(session, period.id))["issues"]
    issue = next(issue for issue in issues if issue["code"] == "HALF_HOLIDAY_PARITY_MISMATCH")
    assert employee.name in issue["message"]
    assert "2026-09-16" in issue["message"]
    assert "配置できる未希望セルがありません" in issue["message"]


def test_period_override_does_not_add_half_day_when_already_balanced(recovery_case):
    session, employee, period, setting, shifts = recovery_case
    setting.holiday_target_units = 1
    setting.paid_leave_target_units = 0
    add_request(session, employee, period, period.start_date, shifts["EARLY_REST"])
    session.commit()
    result = generate_schedule(period.id, time_limit_seconds=5)
    assert "version" in result, result
    assert validate_version(result["version"]["id"]) == []
    half_assignments = list(
        session.scalars(
            select(Assignment).where(
                Assignment.version_id == result["version"]["id"],
                Assignment.shift_type_id.in_([shifts["EARLY_REST"].id, shifts["REST_EARLY"].id]),
            )
        )
    )
    assert len(half_assignments) == 1
    assert half_assignments[0].source == AssignmentSource.REQUEST
    assert not employee.can_auto_half_day


def test_validator_rejects_unpermitted_auto_half_but_accepts_manual_half(recovery_case):
    session, employee, period, _setting, shifts = recovery_case
    context = load_context(session, period.id)
    assignments = {(employee.id, day): shifts["FREE_EARLY"].id for day in context.dates}
    half_key = (employee.id, period.start_date)
    assignments[half_key] = shifts["EARLY_REST"].id
    errors, _ = validate_assignment_map(context, assignments)
    assert any("許可範囲外の半日出勤" in message for message in errors)
    errors, _ = validate_assignment_map(
        context, assignments, assignment_sources={half_key: AssignmentSource.MANUAL}
    )
    assert not any("許可範囲外の半日出勤" in message for message in errors)


@pytest.mark.parametrize("source", ["UI", "EXCEL"])
@pytest.mark.parametrize("initial_post", [True, False])
def test_requested_work_after_night_is_saved_with_warning(recovery_case, source, initial_post):
    from shift_planner.models import ScheduleWarning

    session, employee, period, setting, shifts = recovery_case
    setting.paid_leave_target_units = 0
    codes = (["POST_NIGHT", "FREE_EARLY", "3_NIGHT"] if initial_post
             else ["3_NIGHT", "POST_NIGHT", "FREE_EARLY", "FREE_EARLY"])
    for offset, code in enumerate(codes):
        add_request(session, employee, period, period.start_date + timedelta(days=offset),
                    shifts[code], source=source)
    session.commit()
    context = load_context(session, period.id)
    checked = precheck_context(context)
    assert not checked["issues"]
    assert any("勤務希望を優先" in w["message"] for w in checked["warnings"])
    result = generate_schedule(period.id, time_limit_seconds=5)
    assert "version" in result, result
    version_id = result["version"]["id"]
    assert validate_version(version_id) == []
    warnings = session.scalars(select(ScheduleWarning).where(
        ScheduleWarning.version_id == version_id,
        ScheduleWarning.code == "NIGHT_RECOVERY_REQUEST_OVERRIDE",
    )).all()
    assert len(warnings) == 2
    assert not employee.can_after_night_work


def test_auto_night_cannot_create_recovery_override(recovery_case):
    session, employee, period, _, shifts = recovery_case
    session.add(StaffingGroupRule(
        name="夜勤", scope=RuleScope.DATE, target_date=period.start_date, min_count=1,
        members=[StaffingGroupRuleMember(shift_type_id=shifts["3_NIGHT"].id)],
    ))
    add_request(session, employee, period, period.start_date + timedelta(days=2), shifts["FREE_EARLY"])
    session.commit()
    context = load_context(session, period.id)
    assert solve_context(context, phase=5, time_limit_seconds=5).status == SolverStatus.INFEASIBLE
    assignments = {
        (employee.id, day): shifts[code].id
        for day, code in zip(context.dates, ["3_NIGHT", "POST_NIGHT", "FREE_EARLY", "REST"], strict=True)
    }
    errors, _ = validate_assignment_map(context, assignments)
    assert any("夜勤後休息" in message for message in errors)


def test_requested_night_after_initial_post_keeps_mandatory_successor(recovery_case):
    session, employee, period, _, shifts = recovery_case
    add_request(session, employee, period, period.start_date, shifts["POST_NIGHT"])
    add_request(session, employee, period, period.start_date + timedelta(days=1), shifts["3_NIGHT"])
    session.commit()
    context = load_context(session, period.id)
    result = solve_context(context, phase=5, time_limit_seconds=5)
    assert result.assignments[employee.id, context.dates[2]] == shifts["3_NIGHT"].successor_day1_id
    errors, warnings = validate_assignment_map(context, result.assignments)
    assert not errors
    assert any(w["code"] == "NIGHT_RECOVERY_REQUEST_OVERRIDE" for w in warnings)


def test_diagnosis_checks_night_limit_without_changing_generation(recovery_case):
    from shift_planner.services.diagnostics import diagnose_infeasible

    session, employee, period, _, shifts = recovery_case
    employee.night_max = 0
    session.add(StaffingGroupRule(
        name="夜勤", scope=RuleScope.DATE, target_date=period.start_date, min_count=1,
        members=[StaffingGroupRuleMember(shift_type_id=shifts["3_NIGHT"].id)],
    ))
    add_request(session, employee, period, period.end_date, shifts["FREE_EARLY"])
    session.commit()
    context = load_context(session, period.id)
    result = diagnose_infeasible(period.id, snapshot=context, time_limit_seconds=10)
    check = next(x for x in result["checked_constraints"] if x["type"] == "NIGHT_LIMIT_CHECK")
    assert check["status"] == "VERIFIED"
    assert check["changes"] == [{
        "employee_id": employee.id, "employee_name": employee.name, "before": 0, "after": 1,
    }]
    assert employee.night_max == 0
    assert employee not in session.dirty
    assert solve_context(context, phase=5, time_limit_seconds=3).status == SolverStatus.INFEASIBLE


@pytest.mark.parametrize("status,expected", [
    (SolverStatus.INFEASIBLE, "INFEASIBLE"),
    (SolverStatus.UNKNOWN_TIMEOUT, "UNCONFIRMED"),
    (SolverStatus.FEASIBLE_TIMEOUT, "UNCONFIRMED"),
])
def test_night_limit_diagnosis_requires_valid_solution(recovery_case, monkeypatch, status, expected):
    import time
    from types import SimpleNamespace
    from shift_planner.services import diagnostics

    session, employee, period, _, shifts = recovery_case
    add_request(session, employee, period, period.start_date, shifts["3_NIGHT"])
    session.commit()
    context = load_context(session, period.id)
    monkeypatch.setattr(diagnostics, "solve_context", lambda *a, **kw: SimpleNamespace(
        status=status, assignments={}, extra_early=set(),
    ))
    monkeypatch.setattr(diagnostics, "validate_assignment_map", lambda *a: (["invalid"], []))
    check = diagnostics._night_limit_check(context, time.monotonic(), 30)
    assert check["status"] == expected
    assert not check["changes"]
    assert employee.night_max == 1
