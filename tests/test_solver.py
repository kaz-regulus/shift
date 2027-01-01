from __future__ import annotations

from datetime import date

import pytest
from flask import Flask
from sqlalchemy import select

from shift_planner.db import get_session
from shift_planner.domain import (
    AssignmentSource,
    EmploymentType,
    Floor,
    PeriodStatus,
    RequestType,
    RuleScope,
    ShiftCategory,
    SolverStatus,
    VersionStatus,
)
from shift_planner.models import (
    Assignment,
    Employee,
    EmployeePartNthWeekdayDefault,
    EmployeePartWeeklyDefault,
    EmployeeShiftAllowList,
    EmployeeShiftBan,
    EmployeeShiftCategoryBan,
    EmployeeShiftCategorySequenceBan,
    EmployeeWeekdayShiftCategoryBan,
    ExternalNightLeader,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ScheduleVersion,
    ShiftRequest,
    ShiftType,
    StaffingGroupRule,
    StaffingException,
    StaffingGroupRuleMember,
    StaffingRule,
)
from shift_planner.services import solver as solver_service
from shift_planner.services.precheck import precheck_context
from shift_planner.services.request_staffing import request_only_staffing_minimums
from shift_planner.services.scheduling_context import (
    load_context,
    part_replacement_additions,
    part_replacement_requirements,
)
from shift_planner.services.solver import (
    SolveResult,
    _eligible_shift,
    generate_schedule,
    solve_context,
)
from shift_planner.services.validator import validate_assignment_map, validate_version


def test_daily_staffing_exceptions(app: Flask, simple_period: str) -> None:
    with app.app_context():
        session = get_session()
        base = load_context(session, simple_period)
        shift = base.shifts_by_code["3_DAY"]
        first, second, third = base.dates[:3]
        group = StaffingGroupRule(name="日勤", scope=RuleScope.STANDARD, min_count=2, active=True)
        group.members = [StaffingGroupRuleMember(shift_type_id=shift.id)]
        session.add(group)
        session.flush()
        for day, count in [(second, None), (third, 2)]:
            session.add(StaffingException(period_id=simple_period, target_date=day,
                                          shift_type_id=shift.id, count=count))
        for day, count in [(first, 1), (second, None)]:
            session.add(StaffingException(period_id=simple_period, target_date=day,
                                          group_rule_id=group.id, count=count))
        session.commit()
        context = load_context(session, simple_period, staffing_group_relaxations={
            (group.id, second): 1,
            **{(group.id, day): 1 for day in base.dates[3:]},
        })
        counts = {g.target_date: g.min_count for g in context.staffing_groups if g.rule_id == group.id}
        assert [counts[d] for d in (first, second, third)] == [1, 0, 2]
        assert context.staffing_exceptions == {(second, shift.id): None, (third, shift.id): 2}
        result = solve_context(context, phase=1, time_limit_seconds=10, optimize=False)
        assert result.assignments, result.message
        assert [
            sum(result.assignments[e.id, day] == shift.id for e in context.employees)
            for day in context.dates[:4]
        ] == [1, 0, 2, 1]
        assert validate_assignment_map(context, result.assignments)[0] == []
        employee = context.employees[0]
        employee.excluded_from_staffing_count = True
        assert not _eligible_shift(context, employee, second, shift, 1, {})


def test_fixed_overflow_bounds(app: Flask, simple_period: str) -> None:
    with app.app_context():
        context = load_context(get_session(), simple_period)
        day = context.dates[0]
        shift_id = context.shifts_by_code["3_DAY"].id
        for employee in context.employees:
            context.fixed_assignments[employee.id, day] = shift_id
            context.manual_fixed_assignments.add((employee.id, day))
        for required in (1, None):
            context.staffing_exceptions[day, shift_id] = required
            raw = solver_service.staffing_count_bounds(context, include_fixed=False)
            assert raw[day, shift_id] == (required or 0, True)
            assert solver_service.staffing_count_bounds(context)[day, shift_id] == (2, True)


def test_solver_exact_staffing_and_holiday(app: Flask, simple_period: str) -> None:
    with app.app_context():
        session = get_session()
        for rule in session.scalars(select(StaffingRule)).all():
            rule.required_count = 99
        session.commit()
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        version_id = result["version"]["id"]
        assert validate_version(version_id) == []
        version = session.get(ScheduleVersion, version_id)
        assert version is not None
        assignments = session.scalars(
            select(Assignment).where(Assignment.version_id == version_id)
        ).all()
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
        assert day_shift is not None
        assert absence_shift is not None
        assert all(assignment.shift_type_id != absence_shift.id for assignment in assignments)
        for offset in range(31):
            target = date(2026, 7, 16).fromordinal(date(2026, 7, 16).toordinal() + offset)
            assert (
                sum(
                    assignment.target_date == target
                    and assignment.shift_type_id == day_shift.id
                    for assignment in assignments
                )
                == 1
            )


def test_generate_schedule_reports_performance_with_fixed_worker_count(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        result = generate_schedule(
            simple_period,
            time_limit_seconds=20,
            save=False,
            solver_worker_count=1,
        )

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        performance = result["performance"]
        assert performance["worker_count"] == 1
        assert performance["variable_count"] > 0
        assert performance["model_build_seconds"] >= 0
        assert performance["solver_seconds"] >= 0
        context = load_context(session, simple_period)
        errors, _ = validate_assignment_map(context, result["assignments"])
        assert errors == []


def test_soft_staffing_groups_report_shortfalls_without_changing_normal_generation(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert day_shift is not None
        group = StaffingGroupRule(
            name="3階 入浴",
            scope=RuleScope.DATE,
            target_date=date(2026, 7, 16),
            min_count=2,
            active=True,
        )
        group.members = [StaffingGroupRuleMember(shift_type_id=day_shift.id)]
        session.add(group)
        session.commit()

        hard_result = generate_schedule(simple_period, time_limit_seconds=20, save=False)
        assert "assignments" not in hard_result

        soft_result = generate_schedule(
            simple_period,
            time_limit_seconds=20,
            save=False,
            soft_staffing_groups=True,
        )

        assert "assignments" in soft_result
        assert soft_result["staffing_group_shortfalls"] == [
            {
                "rule_id": group.id,
                "group_name": "3階 入浴",
                "target_date": "2026-07-16",
                "required_count": 2,
                "actual_count": 1,
                "shortage_count": 1,
                "member_shifts": [day_shift.symbol],
            }
        ]



def test_extra_early_shift_type_replaces_extra_early_flag(app: Flask) -> None:
    with app.app_context():
        session = get_session()
        free_early = session.scalar(select(ShiftType).where(ShiftType.code == "FREE_EARLY"))
        extra_early = session.scalar(
            select(ShiftType).where(ShiftType.code == "SHIFT_EXTRA_EARLY")
        )
        assert free_early is not None
        assert extra_early is not None
        free_early.requires_one_staffing = True
        employee = Employee(
            code="E99",
            name="extra-early",
            employment_type=EmploymentType.FULL_TIME,
            primary_floor=Floor.COMMON,
            can_extra_early=True,
            extra_early_max=1,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(employee)
        session.flush()
        period = SchedulePeriod(
            start_date=date(2026, 7, 16),
            end_date=date(2026, 7, 16),
            status=PeriodStatus.DRAFT,
            default_max_consecutive_days=5,
        )
        session.add(period)
        session.flush()
        session.add(
            PeriodEmployeeSetting(
                period_id=period.id,
                employee_id=employee.id,
                holiday_target_units=2,
                paid_leave_target_units=0,
            )
        )
        session.commit()

        result = generate_schedule(period.id, time_limit_seconds=20)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assignment = session.scalar(
            select(Assignment).where(
                Assignment.version_id == result["version"]["id"],
                Assignment.employee_id == employee.id,
                Assignment.target_date == date(2026, 7, 16),
            )
        )
        assert assignment is not None
        assert assignment.shift_type_id == extra_early.id
        assert assignment.symbol_snapshot == "バ早"
        assert assignment.is_extra_early is False
        assert validate_version(result["version"]["id"]) == []


def test_existing_version_hint_does_not_override_constraints(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        first = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in first

        second = generate_schedule(
            simple_period,
            time_limit_seconds=20,
            save=False,
            solver_worker_count=1,
        )

        assert second["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        context = load_context(session, simple_period)
        errors, _ = validate_assignment_map(context, second["assignments"])
        assert errors == []


def test_request_off_is_hard_constraint(app: Flask, simple_period: str) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=date(2026, 7, 20),
                request_type=RequestType.OFF,
                source="TEST",
            )
        )
        session.commit()
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in result
        rest = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assignment = session.scalar(
            select(Assignment).where(
                Assignment.version_id == result["version"]["id"],
                Assignment.employee_id == employee.id,
                Assignment.target_date == date(2026, 7, 20),
            )
        )
        assert assignment is not None
        assert assignment.shift_type_id == rest.id


def test_requested_three_consecutive_non_work_days_are_allowed(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        for target_date in [
            date(2026, 7, 20),
            date(2026, 7, 21),
            date(2026, 7, 22),
        ]:
            session.add(
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=target_date,
                    request_type=RequestType.OFF,
                    source="TEST",
                )
            )
        session.commit()

        result = generate_schedule(simple_period, time_limit_seconds=20)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert validate_version(result["version"]["id"]) == []
        rest = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assert rest is not None
        for target_date in [
            date(2026, 7, 20),
            date(2026, 7, 21),
            date(2026, 7, 22),
        ]:
            assignment = session.scalar(
                select(Assignment).where(
                    Assignment.version_id == result["version"]["id"],
                    Assignment.employee_id == employee.id,
                    Assignment.target_date == target_date,
                )
            )
            assert assignment is not None
            assert assignment.shift_type_id == rest.id


def test_generated_non_work_does_not_extend_requested_two_day_rest_to_three(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        for target_date in [
            date(2026, 7, 20),
            date(2026, 7, 21),
        ]:
            session.add(
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=target_date,
                    request_type=RequestType.OFF,
                    source="TEST",
                )
            )
        session.commit()

        result = generate_schedule(simple_period, time_limit_seconds=20)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert validate_version(result["version"]["id"]) == []
        rest = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assert rest is not None
        for target_date in [date(2026, 7, 19), date(2026, 7, 22)]:
            assignment = session.scalar(
                select(Assignment).where(
                    Assignment.version_id == result["version"]["id"],
                    Assignment.employee_id == employee.id,
                    Assignment.target_date == target_date,
                )
            )
            assert assignment is not None
            assert assignment.shift_type_id != rest.id


def test_relief_stages_fall_back_to_feasibility_search(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, bool]] = []

    def fake_solve_context(*args: object, **kwargs: object) -> SolveResult:
        phase = int(kwargs["phase"])
        optimize = bool(kwargs.get("optimize", True))
        calls.append((phase, optimize))
        if optimize:
            return SolveResult(status=SolverStatus.UNKNOWN_TIMEOUT, phase=phase)
        return SolveResult(
            status=SolverStatus.FEASIBLE_TIMEOUT,
            assignments={("employee", date(2026, 7, 16)): "shift"},
            phase=phase,
        )

    monkeypatch.setattr(solver_service, "solve_context", fake_solve_context)

    result = solver_service.solve_with_relief_stages(object(), time_limit_seconds=5)

    assert result.status == SolverStatus.FEASIBLE_TIMEOUT
    assert result.assignments
    assert calls == [(1, True), (1, False)]


def test_inactive_employee_request_is_preserved_but_ignored(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        request_row = ShiftRequest(
            period_id=simple_period,
            employee_id=employee.id,
            target_date=date(2026, 7, 20),
            request_type=RequestType.OFF,
            source="TEST",
        )
        session.add(request_row)
        employee.active = False
        session.commit()

        context = load_context(session, simple_period)

        assert employee.id not in {item.id for item in context.employees}
        assert (employee.id, date(2026, 7, 20)) not in context.requests
        assert session.get(ShiftRequest, request_row.id) is not None


def test_auto_half_rest_is_available_and_early_paid_stays_available(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        early_paid = session.scalar(select(ShiftType).where(ShiftType.code == "EARLY_PAID"))
        early_rest = session.scalar(select(ShiftType).where(ShiftType.code == "EARLY_REST"))
        assert employee is not None
        assert early_paid is not None
        assert early_rest is not None
        context = load_context(session, simple_period)

        assert _eligible_shift(
            context,
            employee,
            date(2026, 7, 16),
            early_paid,
            1,
            {},
        )
        assert _eligible_shift(
            context,
            employee,
            date(2026, 7, 16),
            early_rest,
            1,
            {},
        )


def test_floor_restriction_and_shift_ban_control_eligibility(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        day_3f = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        day_4f = session.scalar(select(ShiftType).where(ShiftType.code == "4_DAY"))
        assert employee is not None
        assert day_3f is not None
        assert day_4f is not None

        context = load_context(session, simple_period)
        target_date = date(2026, 7, 16)
        assert _eligible_shift(context, employee, target_date, day_3f, 1, {})
        assert not _eligible_shift(context, employee, target_date, day_4f, 1, {})

        employee.can_cross_floor_support = True
        session.commit()
        context = load_context(session, simple_period)
        assert _eligible_shift(context, employee, target_date, day_4f, 3, {})
        assert not _eligible_shift(
            context,
            employee,
            target_date,
            day_4f,
            3,
            {(employee.id, target_date): day_4f.id},
        )

        session.add(EmployeeShiftBan(employee_id=employee.id, shift_type_id=day_3f.id))
        session.commit()
        context = load_context(session, simple_period)
        assert not _eligible_shift(context, employee, target_date, day_3f, 1, {})

        session.add(EmployeeShiftCategoryBan(employee_id=employee.id, category=ShiftCategory.DAY))
        session.commit()
        context = load_context(session, simple_period)
        assert not _eligible_shift(context, employee, target_date, day_4f, 3, {})
        assert not _eligible_shift(
            context,
            employee,
            target_date,
            day_4f,
            3,
            {(employee.id, target_date): day_4f.id},
        )


def test_explicit_cross_floor_request_is_allowed_only_on_requested_date(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        day_4f = session.scalar(select(ShiftType).where(ShiftType.code == "4_DAY"))
        assert employee is not None
        assert day_4f is not None
        employee.primary_floor = Floor.FLOOR_3
        employee.can_cross_floor_support = False
        requested_date = date(2026, 7, 16)
        other_date = date(2026, 7, 17)
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=requested_date,
                request_type=RequestType.SHIFT,
                shift_type_id=day_4f.id,
                source="UI",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        assert _eligible_shift(context, employee, requested_date, day_4f, 1, {})
        assert not _eligible_shift(context, employee, other_date, day_4f, 1, {})

        precheck = precheck_context(context)
        warning = next(
            item
            for item in precheck["ban_overrides"]
            if item["code"] == "REQUEST_FLOOR_OVERRIDDEN"
        )
        assert warning["message"] == (
            f"{employee.name} 2026-07-16 {day_4f.symbol}: "
            f"所属外の勤務「{day_4f.symbol}」を勤務希望によりこの日だけ許可しました。"
        )


def test_explicit_request_overrides_nth_weekday_category_ban(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert day_shift is not None
        target_date = date(2026, 8, 4)  # 第1火曜
        session.add(
            EmployeeWeekdayShiftCategoryBan(
                employee_id=employee.id,
                nth=1,
                weekday=1,
                category=ShiftCategory.DAY,
            )
        )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=target_date,
                request_type=RequestType.SHIFT,
                shift_type_id=day_shift.id,
                source="UI",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        assert _eligible_shift(context, employee, target_date, day_shift, 1, {})
        precheck = precheck_context(context)
        assert not any(
            item.get("code") == "REQUEST_SHIFT_RESTRICTION_CONFLICT"
            for item in precheck["issues"]
        )
        override = next(
            item
            for item in precheck["ban_overrides"]
            if item["employee_id"] == employee.id and item["target_date"] == "2026-08-04"
        )
        assert override["message"] == (
            f"{employee.name} 2026-08-04 {day_shift.symbol}: "
            "第1火曜の日勤禁止を勤務希望により一時解除しました。"
        )
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in result
        assignment = session.scalar(
            select(Assignment).where(
                Assignment.version_id == result["version"]["id"],
                Assignment.employee_id == employee.id,
                Assignment.target_date == target_date,
            )
        )
        assert assignment is not None
        assert assignment.shift_type_id == day_shift.id
        assert validate_version(result["version"]["id"]) == []


def test_part_default_does_not_override_employee_ban(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert day_shift is not None
        target_date = date(2026, 8, 4)
        session.add(EmployeeShiftBan(employee_id=employee.id, shift_type_id=day_shift.id))
        session.add(
            EmployeePartWeeklyDefault(
                employee_id=employee.id,
                weekday=target_date.weekday(),
                request_type=RequestType.SHIFT,
                shift_type_id=day_shift.id,
            )
        )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=target_date,
                request_type=RequestType.SHIFT,
                shift_type_id=day_shift.id,
                source="PART_DEFAULT",
            )
        )
        session.commit()

        context = load_context(session, simple_period)

        assert not _eligible_shift(context, employee, target_date, day_shift, 1, {})
        precheck = precheck_context(context)
        assert any(
            item.get("code") == "REQUEST_SHIFT_RESTRICTION_CONFLICT"
            and "勤務種" in item.get("message", "")
            for item in precheck["issues"]
        )


def test_current_weekly_default_replaces_stale_period_default_but_not_ui_request(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        old_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        current_shift = session.scalar(select(ShiftType).where(ShiftType.code == "4_DAY"))
        assert employee is not None
        assert old_shift is not None
        assert current_shift is not None
        first_day = date(2026, 7, 16)
        second_day = date(2026, 7, 23)
        session.add(
            EmployeePartWeeklyDefault(
                employee_id=employee.id,
                weekday=first_day.weekday(),
                request_type=RequestType.SHIFT,
                shift_type_id=current_shift.id,
            )
        )
        session.add_all(
            [
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=first_day,
                    request_type=RequestType.SHIFT,
                    shift_type_id=old_shift.id,
                    source="PART_DEFAULT",
                ),
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=second_day,
                    request_type=RequestType.SHIFT,
                    shift_type_id=old_shift.id,
                    source="UI",
                ),
            ]
        )
        session.commit()

        context = load_context(session, simple_period)

        assert context.requests[(employee.id, first_day)].shift_type_id == current_shift.id
        assert context.requests[(employee.id, first_day)].source == "PART_DEFAULT"
        assert context.requests[(employee.id, second_day)].shift_type_id == old_shift.id
        assert context.requests[(employee.id, second_day)].source == "UI"

def test_weekday_category_ban_controls_eligibility(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        day_3f = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert day_3f is not None

        session.add(
            EmployeeWeekdayShiftCategoryBan(
                employee_id=employee.id,
                nth=0,
                weekday=date(2026, 7, 20).weekday(),
                category=ShiftCategory.DAY,
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        assert not _eligible_shift(context, employee, date(2026, 7, 20), day_3f, 1, {})
        assert _eligible_shift(context, employee, date(2026, 7, 21), day_3f, 1, {})


def test_category_sequence_ban_is_enforced_by_solver(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        session.add(
            EmployeeShiftCategorySequenceBan(
                employee_id=employee.id,
                preceding_category=ShiftCategory.DAY,
                following_category=ShiftCategory.DAY,
            )
        )
        session.commit()

        result = generate_schedule(simple_period, time_limit_seconds=20)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert validate_version(result["version"]["id"]) == []
        assignments = session.scalars(
            select(Assignment)
            .where(
                Assignment.version_id == result["version"]["id"],
                Assignment.employee_id == employee.id,
            )
            .order_by(Assignment.target_date)
        ).all()
        shifts = {shift.id: shift for shift in session.scalars(select(ShiftType)).all()}
        for previous, current in zip(assignments, assignments[1:], strict=False):
            if current.target_date != previous.target_date.fromordinal(
                previous.target_date.toordinal() + 1
            ):
                continue
            assert not (
                shifts[previous.shift_type_id].category == ShiftCategory.DAY
                and shifts[current.shift_type_id].category == ShiftCategory.DAY
            )


def test_request_only_shift_requires_explicit_request(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        travel = ShiftType(
            code="TRAVEL_REQUEST_ONLY",
            name="出張",
            symbol="出張",
            category=ShiftCategory.TRAVEL,
            floor=Floor.COMMON,
            counts_as_work_day=True,
            counts_toward_staffing=False,
            request_only=True,
        )
        session.add(travel)
        session.commit()

        target_date = date(2026, 7, 16)
        context = load_context(session, simple_period)
        context_employee = next(item for item in context.employees if item.id == employee.id)
        context_travel = context.shifts_by_id[travel.id]
        assert not _eligible_shift(context, context_employee, target_date, context_travel, 1, {})

        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=target_date,
                request_type=RequestType.SHIFT,
                shift_type_id=travel.id,
                source="TEST",
            )
        )
        session.commit()
        context = load_context(session, simple_period)
        context_employee = next(item for item in context.employees if item.id == employee.id)
        context_travel = context.shifts_by_id[travel.id]
        assert _eligible_shift(context, context_employee, target_date, context_travel, 1, {})


def test_request_only_weekday_default_is_treated_as_fixed_employee_setting(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        request_only_shift = ShiftType(
            code="WEEKDAY_REQUEST_ONLY",
            name="曜日既定不可勤務",
            symbol="⑬",
            category=ShiftCategory.EARLY,
            floor=Floor.COMMON,
            counts_as_work_day=True,
            counts_toward_staffing=True,
            request_only=True,
        )
        target_date = date(2026, 7, 16)
        session.add(request_only_shift)
        session.flush()
        session.add(
            EmployeePartWeeklyDefault(
                employee_id=employee.id,
                weekday=target_date.weekday(),
                request_type=RequestType.SHIFT,
                shift_type_id=request_only_shift.id,
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        context_employee = next(item for item in context.employees if item.id == employee.id)
        context_shift = context.shifts_by_id[request_only_shift.id]

        assert _eligible_shift(
            context, context_employee, target_date, context_shift, 1, {}
        )


def test_full_time_request_day_default_allows_unrequested_generation(
    app: Flask,
) -> None:
    with app.app_context():
        session = get_session()
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        request_day = session.scalar(
            select(ShiftType).where(ShiftType.code == "FULL_TIME_REQUEST_DAY")
        )
        assert rest_shift is not None
        assert request_day is not None
        employee = Employee(
            code="REQUEST_DAY_DEFAULT",
            name="○既定職員",
            employment_type=EmploymentType.FULL_TIME,
            primary_floor=Floor.COMMON,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        target_date = date(2026, 7, 16)
        period = SchedulePeriod(
            start_date=target_date,
            end_date=target_date,
            status=PeriodStatus.DRAFT,
            default_max_consecutive_days=5,
            default_holiday_target_units=0,
        )
        session.add_all([employee, period])
        session.flush()
        session.add_all(
            [
                PeriodEmployeeSetting(
                    period_id=period.id,
                    employee_id=employee.id,
                    holiday_target_units=0,
                    paid_leave_target_units=0,
                ),
                EmployeeShiftAllowList(
                    employee_id=employee.id,
                    shift_type_id=request_day.id,
                ),
            ]
        )
        session.commit()

        context = load_context(session, period.id)
        context_employee = context.employees[0]
        context_request_day = context.shifts_by_id[request_day.id]
        assert _eligible_shift(
            context, context_employee, target_date, context_request_day, 1, {}
        )

        result = generate_schedule(period.id, time_limit_seconds=20, save=False)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert result["assignments"][(employee.id, target_date)] == request_day.id
        errors, _ = validate_assignment_map(context, result["assignments"])
        assert errors == []


def test_full_time_employee_can_ignore_holiday_target(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period,
                PeriodEmployeeSetting.employee_id == employee.id,
            )
        )
        assert setting is not None
        setting.holiday_target_units = 100
        session.commit()

        impossible = generate_schedule(simple_period, time_limit_seconds=20, save=False)
        assert "assignments" not in impossible

        employee.ignore_holiday_target = True
        session.commit()
        result = generate_schedule(simple_period, time_limit_seconds=20, save=False)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        context = load_context(session, simple_period)
        errors, _ = validate_assignment_map(context, result["assignments"])
        assert not any("職員Aの公休数" in error for error in errors)


def test_request_only_shift_can_be_used_as_weekday_default(app: Flask) -> None:
    with app.app_context():
        session = get_session()
        shift_13 = ShiftType(
            code="SHIFT_13",
            name="⑬",
            symbol="⑬",
            category=ShiftCategory.EARLY,
            floor=Floor.COMMON,
            counts_as_work_day=True,
            counts_toward_staffing=False,
            request_only=True,
        )
        employee = Employee(
            code="SHIFT_13_DEFAULT",
            name="⑬既定職員",
            employment_type=EmploymentType.FULL_TIME,
            primary_floor=Floor.COMMON,
            ignore_holiday_target=True,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        target_date = date(2026, 10, 16)
        period = SchedulePeriod(
            start_date=target_date,
            end_date=target_date,
            status=PeriodStatus.DRAFT,
            default_max_consecutive_days=5,
            default_holiday_target_units=0,
        )
        session.add_all([shift_13, employee, period])
        session.flush()
        session.add_all(
            [
                PeriodEmployeeSetting(
                    period_id=period.id,
                    employee_id=employee.id,
                    holiday_target_units=0,
                    paid_leave_target_units=0,
                ),
                EmployeeShiftAllowList(
                    employee_id=employee.id,
                    shift_type_id=shift_13.id,
                ),
                EmployeePartWeeklyDefault(
                    employee_id=employee.id,
                    weekday=target_date.weekday(),
                    request_type=RequestType.SHIFT,
                    shift_type_id=shift_13.id,
                ),
            ]
        )
        session.commit()

        result = generate_schedule(period.id, time_limit_seconds=20, save=False)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert result["assignments"][(employee.id, target_date)] == shift_13.id
        context = load_context(session, period.id)
        errors, _ = validate_assignment_map(context, result["assignments"])
        assert errors == []


def test_part_time_request_day_default_still_requires_explicit_request(
    app: Flask,
) -> None:
    with app.app_context():
        session = get_session()
        part_request_day = session.scalar(
            select(ShiftType).where(ShiftType.code == "PART_TIME_REQUEST_DAY")
        )
        assert part_request_day is not None
        employee = Employee(
            code="PART_REQUEST_DAY_DEFAULT",
            name="☆既定職員",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.COMMON,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        target_date = date(2026, 7, 16)
        period = SchedulePeriod(
            start_date=target_date,
            end_date=target_date,
            status=PeriodStatus.DRAFT,
            default_max_consecutive_days=5,
            default_holiday_target_units=0,
        )
        session.add_all([employee, period])
        session.flush()
        session.add_all(
            [
                PeriodEmployeeSetting(
                    period_id=period.id,
                    employee_id=employee.id,
                    holiday_target_units=0,
                    paid_leave_target_units=0,
                ),
                EmployeeShiftAllowList(
                    employee_id=employee.id,
                    shift_type_id=part_request_day.id,
                ),
            ]
        )
        session.commit()

        context = load_context(session, period.id)
        assert not _eligible_shift(
            context,
            context.employees[0],
            target_date,
            context.shifts_by_id[part_request_day.id],
            1,
            {},
        )


def test_requested_request_only_counted_shift_sets_staffing_minimum(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        requested_shift = ShiftType(
            code="REQUEST_ONLY_COUNTED",
            name="Request only counted",
            symbol="F",
            category=ShiftCategory.EARLY,
            floor=Floor.COMMON,
            counts_as_work_day=True,
            counts_toward_staffing=True,
            request_only=True,
            allow_without_staffing_rule=False,
        )
        session.add(requested_shift)
        session.flush()
        setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period,
                PeriodEmployeeSetting.employee_id == employee.id,
            )
        )
        assert setting is not None
        setting.holiday_target_units -= 2
        target_date = date(2026, 7, 16)
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=target_date,
                request_type=RequestType.SHIFT,
                shift_type_id=requested_shift.id,
                source="UI",
            )
        )
        session.commit()

        result = generate_schedule(simple_period, time_limit_seconds=20, save=False)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert result["assignments"][(employee.id, target_date)] == requested_shift.id


def test_uncounted_request_only_shift_does_not_set_staffing_minimum(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        requested_shift = ShiftType(
            code="CUSTOM_UNCOUNTED_REQUEST_DAY",
            name="正社員希望日勤",
            symbol="○",
            category=ShiftCategory.DAY,
            floor=Floor.COMMON,
            counts_as_work_day=True,
            counts_toward_staffing=False,
            request_only=True,
            allow_without_staffing_rule=False,
        )
        session.add(requested_shift)
        session.flush()
        target_date = date(2026, 7, 16)
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=target_date,
                request_type=RequestType.SHIFT,
                shift_type_id=requested_shift.id,
                source="UI",
            )
        )
        session.commit()

        context = load_context(session, simple_period)

        assert request_only_staffing_minimums(context) == {}


def test_employee_excluded_from_staffing_count_does_not_satisfy_exact_staffing(
    app: Flask,
) -> None:
    with app.app_context():
        session = get_session()
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert day_shift is not None
        day_shift.requires_one_staffing = True
        excluded_employee = Employee(
            code="EXCLUDED_COUNT",
            name="人数除外",
            employment_type=EmploymentType.FULL_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
            excluded_from_staffing_count=True,
        )
        countable_employee = Employee(
            code="COUNTABLE",
            name="人数対象",
            employment_type=EmploymentType.FULL_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add_all([excluded_employee, countable_employee])
        session.flush()
        target_date = date(2026, 7, 16)
        period = SchedulePeriod(
            start_date=target_date,
            end_date=target_date,
            status=PeriodStatus.DRAFT,
            default_max_consecutive_days=5,
        )
        session.add(period)
        session.flush()
        session.add_all(
            [
                PeriodEmployeeSetting(
                    period_id=period.id,
                    employee_id=excluded_employee.id,
                    holiday_target_units=0,
                    paid_leave_target_units=0,
                ),
                PeriodEmployeeSetting(
                    period_id=period.id,
                    employee_id=countable_employee.id,
                    holiday_target_units=0,
                    paid_leave_target_units=0,
                ),
            ]
        )
        session.add(
            ShiftRequest(
                period_id=period.id,
                employee_id=excluded_employee.id,
                target_date=target_date,
                request_type=RequestType.SHIFT,
                shift_type_id=day_shift.id,
                source="UI",
            )
        )
        session.commit()

        result = generate_schedule(period.id, time_limit_seconds=20, save=False)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert result["assignments"][(excluded_employee.id, target_date)] == day_shift.id
        context = load_context(session, period.id)
        employees_by_id = {item.id: item for item in context.employees}
        countable_day_assignments = [
            employee_id
            for (employee_id, assignment_date), shift_id in result["assignments"].items()
            if assignment_date == target_date
            and shift_id == day_shift.id
            and not employees_by_id[employee_id].excluded_from_staffing_count
        ]
        assert len(countable_day_assignments) == 1
        errors, _ = validate_assignment_map(context, result["assignments"])
        assert errors == []


def test_employee_excluded_from_staffing_count_does_not_satisfy_staffing_group(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assert employee is not None
        assert day_shift is not None
        assert rest_shift is not None
        employee.excluded_from_staffing_count = True
        group_date = date(2026, 7, 16)
        group = StaffingGroupRule(
            name="カウント除外検証",
            scope=RuleScope.DATE,
            target_date=group_date,
            min_count=1,
            active=True,
        )
        group.members = [StaffingGroupRuleMember(shift_type_id=day_shift.id)]
        session.add(group)
        session.commit()
        context = load_context(session, simple_period)
        assignment_map = {
            (context_employee.id, target_date): rest_shift.id
            for context_employee in context.employees
            for target_date in context.dates
            if context_employee.is_available(target_date)
        }
        assignment_map[(employee.id, group_date)] = day_shift.id

        errors, _ = validate_assignment_map(context, assignment_map)

        assert any("カウント除外検証" in message for message in errors)


def test_part_time_only_shift_rejects_full_time_even_with_request(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        part_shift = ShiftType(
            code="PART_ONLY_VALIDATION",
            name="パート限定",
            symbol="③",
            category=ShiftCategory.DAY,
            floor=Floor.FLOOR_3,
            counts_toward_staffing=False,
            request_only=True,
            part_time_only=True,
        )
        session.add(part_shift)
        session.flush()
        target_date = date(2026, 7, 16)
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=target_date,
                request_type=RequestType.SHIFT,
                shift_type_id=part_shift.id,
                source="TEST",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        context_employee = next(item for item in context.employees if item.id == employee.id)
        context_shift = context.shifts_by_id[part_shift.id]
        assert not _eligible_shift(context, context_employee, target_date, context_shift, 1, {})

        employee.employment_type = EmploymentType.PART_TIME
        session.commit()
        context = load_context(session, simple_period)
        context_employee = next(item for item in context.employees if item.id == employee.id)
        context_shift = context.shifts_by_id[part_shift.id]
        assert _eligible_shift(context, context_employee, target_date, context_shift, 1, {})


def test_staffing_group_lower_bound_is_generated_and_validated(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        group_date = date(2026, 7, 20)
        member_shifts = session.scalars(
            select(ShiftType).where(
                ShiftType.code.in_(["FREE_EARLY", "3_LATE", "EARLY_REST", "EARLY_PAID"])
            )
        ).all()
        member_ids = {shift.id for shift in member_shifts}
        assert len(member_ids) == 4

        first_setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period
            )
        )
        assert first_setting is not None
        first_setting.holiday_target_units -= 2
        group = StaffingGroupRule(
            name="早出グループ 月曜 1名以上",
            scope=RuleScope.DATE,
            target_date=group_date,
            min_count=1,
            active=True,
        )
        group.members = [
            StaffingGroupRuleMember(shift_type_id=shift_id) for shift_id in sorted(member_ids)
        ]
        session.add(group)
        session.commit()

        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        version_id = result["version"]["id"]
        assert validate_version(version_id) == []
        assignments = session.scalars(
            select(Assignment).where(Assignment.version_id == version_id)
        ).all()
        assert (
            sum(
                assignment.target_date == group_date
                and assignment.shift_type_id in member_ids
                for assignment in assignments
            )
            >= 1
        )

        context = load_context(session, simple_period)
        assignment_map = {
            (assignment.employee_id, assignment.target_date): assignment.shift_type_id
            for assignment in assignments
        }
        early_3f = session.scalar(select(ShiftType).where(ShiftType.code == "3_EARLY"))
        assert early_3f is not None
        for assignment in assignments:
            if assignment.target_date == group_date and assignment.shift_type_id in member_ids:
                assignment_map[(assignment.employee_id, group_date)] = early_3f.id
        errors, _ = validate_assignment_map(context, assignment_map)
        assert any("勤務グループ" in message for message in errors)


def test_part_weekly_default_and_off_request_generate_relief_late(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        full_time_settings = session.scalars(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period
            )
        ).all()
        assert len(full_time_settings) == 2
        full_time_settings[0].holiday_target_units = 26
        full_time_settings[1].holiday_target_units = 28

        part_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        relief_shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "3_RELIEF_LATE")
        )
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assert part_shift is not None
        assert relief_shift is not None
        assert rest_shift is not None
        part_employee = Employee(
            code="P01",
            name="3階パート",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(part_employee)
        session.flush()
        session.add(
            PeriodEmployeeSetting(
                period_id=simple_period,
                employee_id=part_employee.id,
                holiday_target_units=56,
                paid_leave_target_units=0,
            )
        )
        session.add(
            EmployeePartWeeklyDefault(
                employee_id=part_employee.id,
                weekday=0,
                request_type=RequestType.SHIFT,
                shift_type_id=part_shift.id,
            )
        )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=part_employee.id,
                target_date=date(2026, 7, 27),
                request_type=RequestType.OFF,
                source="TEST",
            )
        )
        session.commit()

        result = generate_schedule(simple_period, time_limit_seconds=20, save=False)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        context = load_context(session, simple_period)
        mondays = [target_date for target_date in context.dates if target_date.weekday() == 0]
        for target_date in mondays:
            expected_shift_id = (
                rest_shift.id if target_date == date(2026, 7, 27) else part_shift.id
            )
            assert result["assignments"][(part_employee.id, target_date)] == expected_shift_id
            expected_relief_count = 1 if target_date == date(2026, 7, 27) else 0
            assert (
                sum(
                    assigned_date == target_date and shift_id == relief_shift.id
                    for (_employee_id, assigned_date), shift_id in result[
                        "assignments"
                    ].items()
                )
                == expected_relief_count
            )
        errors, _ = validate_assignment_map(context, result["assignments"])
        assert errors == []


def test_common_relief_late_shift_covers_absent_part_default(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        for code in ("3_RELIEF_LATE", "4_RELIEF_LATE"):
            specific_relief = session.scalar(select(ShiftType).where(ShiftType.code == code))
            assert specific_relief is not None
            specific_relief.active = False
        common_relief = ShiftType(
            code="SHIFT_LATE_F",
            name="遅F",
            symbol="遅F",
            floor=Floor.COMMON,
            category=ShiftCategory.LATE,
            display_order=900,
            counts_as_work_day=True,
            counts_toward_staffing=True,
        )
        session.add(common_relief)
        full_time_settings = session.scalars(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period
            )
        ).all()
        full_time_settings[0].holiday_target_units = 26
        full_time_settings[1].holiday_target_units = 28

        part_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        rest_shift = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        assert part_shift is not None
        assert rest_shift is not None
        part_employee = Employee(
            code="P05",
            name="3階パート",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(part_employee)
        session.flush()
        session.add(
            PeriodEmployeeSetting(
                period_id=simple_period,
                employee_id=part_employee.id,
                holiday_target_units=56,
                paid_leave_target_units=0,
            )
        )
        session.add(
            EmployeePartWeeklyDefault(
                employee_id=part_employee.id,
                weekday=0,
                request_type=RequestType.SHIFT,
                shift_type_id=part_shift.id,
            )
        )
        target = date(2026, 7, 27)
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=part_employee.id,
                target_date=target,
                request_type=RequestType.OFF,
                source="TEST",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        additions = part_replacement_additions(context)
        requirements = part_replacement_requirements(context)

        assert additions[(target, common_relief.id)] == 1
        assert [
            (item.target_date, item.marker, item.shift_type_id, item.required_count)
            for item in requirements
        ] == [(target, "3", common_relief.id, 1)]

        result = generate_schedule(simple_period, time_limit_seconds=20, save=False)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert result["assignments"][(part_employee.id, target)] == rest_shift.id
        assigned_relief = [
            employee_id
            for (employee_id, assigned_date), shift_id in result["assignments"].items()
            if assigned_date == target and shift_id == common_relief.id
        ]
        assert len(assigned_relief) == 1
        assigned_employee = session.get(Employee, assigned_relief[0])
        assert assigned_employee is not None
        assert assigned_employee.primary_floor in {Floor.FLOOR_3, Floor.COMMON}
        errors, _ = validate_assignment_map(context, result["assignments"])
        assert errors == []


def test_common_relief_late_counts_both_floor_absences(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        for code in ("3_RELIEF_LATE", "4_RELIEF_LATE"):
            specific_relief = session.scalar(select(ShiftType).where(ShiftType.code == code))
            assert specific_relief is not None
            specific_relief.active = False
        common_relief = ShiftType(
            code="SHIFT_LATE_F",
            name="遅F",
            symbol="遅F",
            floor=Floor.COMMON,
            category=ShiftCategory.LATE,
            display_order=900,
            counts_as_work_day=True,
            counts_toward_staffing=True,
        )
        session.add(common_relief)
        part_shift_3 = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        part_shift_4 = session.scalar(select(ShiftType).where(ShiftType.code == "4_PART"))
        assert part_shift_3 is not None
        assert part_shift_4 is not None
        target = date(2026, 7, 27)
        part_employees = [
            Employee(
                code="P06",
                name="3階パート",
                employment_type=EmploymentType.PART_TIME,
                primary_floor=Floor.FLOOR_3,
                night_min=0,
                night_target=0,
                night_max=0,
            ),
            Employee(
                code="P07",
                name="4階パート",
                employment_type=EmploymentType.PART_TIME,
                primary_floor=Floor.FLOOR_4,
                night_min=0,
                night_target=0,
                night_max=0,
            ),
        ]
        session.add_all(part_employees)
        session.flush()
        for employee, part_shift in zip(
            part_employees,
            [part_shift_3, part_shift_4],
            strict=True,
        ):
            session.add(
                PeriodEmployeeSetting(
                    period_id=simple_period,
                    employee_id=employee.id,
                    holiday_target_units=56,
                    paid_leave_target_units=0,
                )
            )
            session.add(
                EmployeePartWeeklyDefault(
                    employee_id=employee.id,
                    weekday=0,
                    request_type=RequestType.SHIFT,
                    shift_type_id=part_shift.id,
                )
            )
            session.add(
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=target,
                    request_type=RequestType.OFF,
                    source="TEST",
                )
            )
        session.commit()

        context = load_context(session, simple_period)
        additions = part_replacement_additions(context)
        requirements = part_replacement_requirements(context)

        assert additions[(target, common_relief.id)] == 2
        assert {
            (item.target_date, item.marker, item.shift_type_id, item.required_count)
            for item in requirements
        } == {
            (target, "3", common_relief.id, 1),
            (target, "4", common_relief.id, 1),
        }
        for count, markers in [(1, ["34"]), (2, ["3", "4"]), (None, [])]:
            key = target, common_relief.id
            context.staffing_exceptions[key] = count
            assert [r.marker for r in part_replacement_requirements(context)] == markers
            assert key not in part_replacement_additions(context)
            assert solver_service.staffing_count_bounds(context)[key] == (count or 0, True)

        context.staffing_exceptions[key] = 1
        full_time = [e for e in context.employees if e.employment_type == EmploymentType.FULL_TIME]
        context.settings[full_time[0].id].holiday_target_units -= 2
        result = solve_context(context, phase=1, time_limit_seconds=10, optimize=False)
        assert result.assignments, result.message
        assert sum(result.assignments[e.id, target] == common_relief.id for e in full_time) == 1
        assert validate_assignment_map(context, result.assignments)[0] == []


def test_part_weekly_default_without_absence_does_not_generate_relief_late(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        part_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        relief_shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "3_RELIEF_LATE")
        )
        assert part_shift is not None
        assert relief_shift is not None
        part_employee = Employee(
            code="P03",
            name="3階パート",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(part_employee)
        session.flush()
        session.add(
            PeriodEmployeeSetting(
                period_id=simple_period,
                employee_id=part_employee.id,
                holiday_target_units=56,
                paid_leave_target_units=0,
            )
        )
        session.add(
            EmployeePartWeeklyDefault(
                employee_id=part_employee.id,
                weekday=0,
                request_type=RequestType.SHIFT,
                shift_type_id=part_shift.id,
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        additions = part_replacement_additions(context)

        assert all(
            shift_id != relief_shift.id
            for (_target_date, shift_id) in additions
        )


def test_other_employee_part_marker_prevents_relief_late(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        part_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        relief_shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "3_RELIEF_LATE")
        )
        assert part_shift is not None
        assert relief_shift is not None
        target = date(2026, 7, 27)
        absent_employee = Employee(
            code="P08",
            name="休希望の3階パート",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        working_employee = Employee(
            code="P09",
            name="出勤する3階パート",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add_all([absent_employee, working_employee])
        session.flush()
        for employee in (absent_employee, working_employee):
            session.add(
                PeriodEmployeeSetting(
                    period_id=simple_period,
                    employee_id=employee.id,
                    holiday_target_units=56,
                    paid_leave_target_units=0,
                )
            )
            session.add(
                EmployeePartWeeklyDefault(
                    employee_id=employee.id,
                    weekday=0,
                    request_type=RequestType.SHIFT,
                    shift_type_id=part_shift.id,
                )
            )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=absent_employee.id,
                target_date=target,
                request_type=RequestType.OFF,
                source="TEST",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        additions = part_replacement_additions(context)
        assert (target, relief_shift.id) not in additions

        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=working_employee.id,
                target_date=target,
                request_type=RequestType.OFF,
                source="TEST",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        additions = part_replacement_additions(context)
        requirements = part_replacement_requirements(context)
        assert additions[(target, relief_shift.id)] == 1
        assert [
            (item.target_date, item.marker, item.shift_type_id, item.required_count)
            for item in requirements
            if item.target_date == target and item.marker == "3"
        ] == [(target, "3", relief_shift.id, 1)]


def test_part_nth_default_off_request_and_relief_request_share_relief_count(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        part_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        relief_shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "3_RELIEF_LATE")
        )
        full_time = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert part_shift is not None
        assert relief_shift is not None
        assert full_time is not None
        part_employee = Employee(
            code="P02",
            name="第4月曜パート",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(part_employee)
        session.flush()
        session.add(
            PeriodEmployeeSetting(
                period_id=simple_period,
                employee_id=part_employee.id,
                holiday_target_units=58,
                paid_leave_target_units=0,
            )
        )
        target = date(2026, 7, 27)
        session.add(
            EmployeePartNthWeekdayDefault(
                employee_id=part_employee.id,
                nth=4,
                weekday=0,
                request_type=RequestType.SHIFT,
                shift_type_id=part_shift.id,
            )
        )
        session.add_all(
            [
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=part_employee.id,
                    target_date=target,
                    request_type=RequestType.OFF,
                    source="UI",
                ),
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=full_time.id,
                    target_date=target,
                    request_type=RequestType.SHIFT,
                    shift_type_id=relief_shift.id,
                    source="UI",
                ),
            ]
        )
        session.commit()

        context = load_context(session, simple_period)
        additions = part_replacement_additions(context)

        assert additions[(target, relief_shift.id)] == 1


def test_relief_late_request_adds_required_replacement_count(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        relief_shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "3_RELIEF_LATE")
        )
        full_time = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert relief_shift is not None
        assert full_time is not None
        target = date(2026, 7, 21)
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=full_time.id,
                target_date=target,
                request_type=RequestType.SHIFT,
                shift_type_id=relief_shift.id,
                source="UI",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        additions = part_replacement_additions(context)

        assert additions[(target, relief_shift.id)] == 1


def test_explicit_part_shift_request_does_not_add_relief_late(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        part_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_PART"))
        relief_shift = session.scalar(
            select(ShiftType).where(ShiftType.code == "3_RELIEF_LATE")
        )
        assert part_shift is not None
        assert relief_shift is not None
        part_employee = Employee(
            code="P04",
            name="3階パート希望",
            employment_type=EmploymentType.PART_TIME,
            primary_floor=Floor.FLOOR_3,
            night_min=0,
            night_target=0,
            night_max=0,
        )
        session.add(part_employee)
        session.flush()
        session.add(
            PeriodEmployeeSetting(
                period_id=simple_period,
                employee_id=part_employee.id,
                holiday_target_units=59,
                paid_leave_target_units=0,
            )
        )
        target = date(2026, 7, 21)
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=part_employee.id,
                target_date=target,
                request_type=RequestType.SHIFT,
                shift_type_id=part_shift.id,
                source="UI",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        additions = part_replacement_additions(context)

        assert (target, relief_shift.id) not in additions


def test_allow_without_staffing_rule_allows_unruled_extra_staffing(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        free_early = session.scalar(select(ShiftType).where(ShiftType.code == "FREE_EARLY"))
        assert employee is not None
        assert free_early is not None
        assert free_early.allow_without_staffing_rule
        setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period,
                PeriodEmployeeSetting.employee_id == employee.id,
            )
        )
        assert setting is not None
        setting.holiday_target_units -= 2
        session.commit()

        target_date = date(2026, 7, 16)
        result = generate_schedule(
            simple_period,
            time_limit_seconds=20,
            fixed_assignments={(employee.id, target_date): free_early.id},
            save=False,
        )

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        assert result["assignments"][(employee.id, target_date)] == free_early.id
        context = load_context(session, simple_period)
        errors, _ = validate_assignment_map(context, result["assignments"])
        assert errors == []


def test_unruled_counted_shift_is_still_zero_when_not_marked_flexible(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        blocked = ShiftType(
            code="UNRULED_BLOCKED",
            name="Unruled blocked",
            symbol="UB",
            category=ShiftCategory.DAY,
            floor=Floor.COMMON,
            counts_as_work_day=True,
            counts_toward_staffing=True,
            allow_without_staffing_rule=False,
        )
        session.add(blocked)
        setting = session.scalar(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == simple_period,
                PeriodEmployeeSetting.employee_id == employee.id,
            )
        )
        assert setting is not None
        setting.holiday_target_units -= 2
        session.commit()

        target_date = date(2026, 7, 16)
        result = generate_schedule(
            simple_period,
            time_limit_seconds=20,
            fixed_assignments={(employee.id, target_date): blocked.id},
            manual_fixed_assignments=set(),
            save=False,
        )

        assert result["status"] not in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }


        manual = generate_schedule(
            simple_period,
            time_limit_seconds=20,
            fixed_assignments={(employee.id, target_date): blocked.id},
            manual_fixed_assignments={(employee.id, target_date)},
            save=False,
        )
        assert manual["assignments"][employee.id, target_date] == blocked.id
        context = load_context(
            session, simple_period, fixed_assignments={(employee.id, target_date): blocked.id}
        )
        assert validate_assignment_map(context, manual["assignments"])[0] == []


def test_validator_rejects_unrequested_request_only_shift(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in result
        version = session.get(ScheduleVersion, result["version"]["id"])
        assert version is not None
        travel = ShiftType(
            code="TRAVEL_VALIDATION",
            name="出張",
            symbol="出張",
            category=ShiftCategory.TRAVEL,
            floor=Floor.COMMON,
            counts_as_work_day=True,
            counts_toward_staffing=False,
            request_only=True,
        )
        session.add(travel)
        session.commit()

        context = load_context(session, simple_period)
        assignments = {
            (item.employee_id, item.target_date): item.shift_type_id
            for item in session.scalars(
                select(Assignment).where(Assignment.version_id == version.id)
            ).all()
        }
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        assignments[(employee.id, date(2026, 7, 16))] = travel.id

        errors, _ = validate_assignment_map(context, assignments)

        assert any("希望時のみ勤務" in message for message in errors)


def test_validator_rejects_full_time_part_time_only_shift_with_request(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in result
        version = session.get(ScheduleVersion, result["version"]["id"])
        assert version is not None
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        assert employee is not None
        part_shift = ShiftType(
            code="PART_ONLY_VALIDATOR",
            name="パート限定",
            symbol="③",
            category=ShiftCategory.DAY,
            floor=Floor.FLOOR_3,
            counts_toward_staffing=False,
            request_only=True,
            part_time_only=True,
        )
        session.add(part_shift)
        session.flush()
        target_date = date(2026, 7, 16)
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=target_date,
                request_type=RequestType.SHIFT,
                shift_type_id=part_shift.id,
                source="TEST",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        assignments = {
            (item.employee_id, item.target_date): item.shift_type_id
            for item in session.scalars(
                select(Assignment).where(Assignment.version_id == version.id)
            ).all()
        }
        assignments[(employee.id, target_date)] = part_shift.id

        errors, _ = validate_assignment_map(context, assignments)

        assert any("パート限定勤務" in message for message in errors)


def test_validator_reports_unknown_shift_ids_without_crashing(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in result
        version = session.get(ScheduleVersion, result["version"]["id"])
        assert version is not None
        assignments = {
            (item.employee_id, item.target_date): item.shift_type_id
            for item in session.scalars(
                select(Assignment).where(Assignment.version_id == version.id)
            ).all()
        }
        first_key = next(iter(assignments))
        assignments[first_key] = "SHIFT_3_LATE"
        context = load_context(session, simple_period)

        errors, _ = validate_assignment_map(context, assignments)

        assert any("存在しない勤務区分" in message for message in errors)
def test_start_date_post_night_request_uses_virtual_previous_night(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        post_night = session.scalar(select(ShiftType).where(ShiftType.code == "POST_NIGHT"))
        assert employee is not None
        assert post_night is not None
        employee.can_work_night = True
        employee.night_max = 1
        setting = session.get(PeriodEmployeeSetting, (simple_period, employee.id))
        assert setting is not None
        setting.holiday_target_units = 20
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=date(2026, 7, 16),
                request_type=RequestType.SHIFT,
                shift_type_id=post_night.id,
                source="TEST",
            )
        )
        session.commit()

        result = generate_schedule(simple_period, time_limit_seconds=20)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        version_id = result["version"]["id"]
        assert validate_version(version_id) == []
        assignments = {
            item.target_date: item.shift_type
            for item in session.scalars(
                select(Assignment).where(
                    Assignment.version_id == version_id,
                    Assignment.employee_id == employee.id,
                )
            ).all()
        }
        assert assignments[date(2026, 7, 16)].id == post_night.id
        assert assignments[date(2026, 7, 17)].category == ShiftCategory.REST


def test_precheck_allows_paid_leave_two_days_after_requested_night(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        night = session.scalar(select(ShiftType).where(ShiftType.code == "3_NIGHT"))
        post_night = session.scalar(select(ShiftType).where(ShiftType.code == "POST_NIGHT"))
        assert employee is not None
        assert night is not None
        assert post_night is not None
        employee.can_work_night = True
        employee.night_max = 2
        session.add_all(
            [
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=date(2026, 7, 20),
                    request_type=RequestType.SHIFT,
                    shift_type_id=night.id,
                    source="TEST",
                ),
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=date(2026, 7, 21),
                    request_type=RequestType.SHIFT,
                    shift_type_id=post_night.id,
                    source="TEST",
                ),
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=date(2026, 7, 22),
                    request_type=RequestType.PAID_LEAVE,
                    source="TEST",
                ),
            ]
        )
        session.commit()

        precheck = precheck_context(load_context(session, simple_period))

        assert not any(
            item["code"] == "NIGHT_DAY2_REQUEST_CONFLICT" for item in precheck["issues"]
        )


def test_precheck_reports_internal_leader_and_post_shift_on_external_leader_date(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        leader = session.scalar(select(ShiftType).where(ShiftType.code == "NIGHT_LEADER"))
        leader_post = session.scalar(
            select(ShiftType).where(ShiftType.code == "LEADER_POST_NIGHT")
        )
        assert employee is not None
        assert leader is not None
        assert leader_post is not None
        employee.can_work_night = True
        employee.can_be_night_leader = True
        employee.night_max = 2
        session.add(
            ExternalNightLeader(
                period_id=simple_period,
                target_date=date(2026, 7, 20),
                name="外部担当者",
            )
        )
        session.add_all(
            [
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=date(2026, 7, 20),
                    request_type=RequestType.SHIFT,
                    shift_type_id=leader.id,
                    source="TEST",
                ),
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=date(2026, 7, 21),
                    request_type=RequestType.SHIFT,
                    shift_type_id=leader_post.id,
                    source="TEST",
                ),
            ]
        )
        session.commit()

        precheck = precheck_context(load_context(session, simple_period))
        codes = {item["code"] for item in precheck["issues"]}

        assert "EXTERNAL_NIGHT_LEADER_REQUEST_CONFLICT" in codes
        assert "EXTERNAL_NIGHT_LEADER_POST_REQUEST_CONFLICT" in codes


def test_start_date_post_night_request_conflicts_with_previous_final(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        rest = session.scalar(select(ShiftType).where(ShiftType.code == "REST"))
        post_night = session.scalar(select(ShiftType).where(ShiftType.code == "POST_NIGHT"))
        assert employee is not None
        assert rest is not None
        assert post_night is not None
        previous_period = SchedulePeriod(
            start_date=date(2026, 6, 16),
            end_date=date(2026, 7, 15),
            status=PeriodStatus.CLOSED,
            default_max_consecutive_days=5,
        )
        session.add(previous_period)
        session.flush()
        previous_version = ScheduleVersion(
            period_id=previous_period.id,
            version_number=1,
            status=VersionStatus.FINAL,
            reason="TEST",
            solver_status=SolverStatus.SUCCESS,
            solver_seconds=0,
            input_fingerprint="previous",
        )
        session.add(previous_version)
        session.flush()
        session.add(
            Assignment(
                version_id=previous_version.id,
                employee_id=employee.id,
                target_date=date(2026, 7, 15),
                shift_type_id=rest.id,
                symbol_snapshot=rest.symbol,
                source=AssignmentSource.GENERATED,
            )
        )
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=date(2026, 7, 16),
                request_type=RequestType.SHIFT,
                shift_type_id=post_night.id,
                source="TEST",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        precheck = precheck_context(context)

        assert any(
            issue["code"] == "START_POST_NIGHT_PREVIOUS_FINAL_CONFLICT"
            for issue in precheck["issues"]
        )


def test_requested_work_over_max_consecutive_is_precheck_error(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        day_shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        assert employee is not None
        assert day_shift is not None
        for offset in range(6):
            session.add(
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=date(2026, 7, 16).fromordinal(
                        date(2026, 7, 16).toordinal() + offset
                    ),
                    request_type=RequestType.SHIFT,
                    shift_type_id=day_shift.id,
                    source="TEST",
                )
            )
        session.commit()

        context = load_context(session, simple_period)
        precheck = precheck_context(context)

        assert any(
            issue["code"] == "MAX_CONSECUTIVE_REQUEST_EXCEEDS_LIMIT"
            and issue["employee_id"] == employee.id
            for issue in precheck["issues"]
        )


@pytest.mark.parametrize("can_auto_half_day", [True, False])
def test_half_holiday_parity_precheck_warns_and_generation_adds_auto_half_holiday(
    app: Flask, simple_period: str, can_auto_half_day: bool
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        early_rest = session.scalar(select(ShiftType).where(ShiftType.code == "EARLY_REST"))
        rest_early = session.scalar(select(ShiftType).where(ShiftType.code == "REST_EARLY"))
        assert employee is not None
        assert early_rest is not None
        assert rest_early is not None
        employee.can_auto_half_day = can_auto_half_day
        setting = session.get(PeriodEmployeeSetting, (simple_period, employee.id))
        assert setting is not None
        setting.holiday_target_units = 20
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=date(2026, 7, 17),
                request_type=RequestType.SHIFT,
                shift_type_id=early_rest.id,
                source="TEST",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        precheck = precheck_context(context)

        assert any(
            warning["code"] == (
                "HALF_HOLIDAY_AUTO_REST_AVAILABLE" if can_auto_half_day
                else "HALF_HOLIDAY_PERIOD_OVERRIDE"
            )
            and warning["employee_id"] == employee.id
            for warning in precheck["warnings"]
        )
        assert all(
            issue["code"] != "HALF_HOLIDAY_PARITY_MISMATCH"
            for issue in precheck["issues"]
        )

        result = generate_schedule(simple_period, time_limit_seconds=20)

        assert result["status"] in {
            SolverStatus.SUCCESS.value,
            SolverStatus.FEASIBLE_TIMEOUT.value,
        }
        version_id = result["version"]["id"]
        assert validate_version(version_id) == []
        half_assignments = [
            item
            for item in session.scalars(
                select(Assignment)
                .where(
                    Assignment.version_id == version_id,
                    Assignment.employee_id == employee.id,
                )
            ).all()
            if item.shift_type_id in {early_rest.id, rest_early.id}
        ]
        assert len(half_assignments) == 2
        assert employee.can_auto_half_day == can_auto_half_day
        assert {item.target_date for item in half_assignments} >= {date(2026, 7, 17)}

        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=date(2026, 7, 18),
                request_type=RequestType.SHIFT,
                shift_type_id=rest_early.id,
                source="TEST",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        precheck = precheck_context(context)

        assert all(
            issue["code"] != "HALF_HOLIDAY_PARITY_MISMATCH"
            for issue in precheck["issues"]
        )


def test_auto_half_holiday_disabled_defaults_do_not_enable_period_override(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        early_rest = session.scalar(select(ShiftType).where(ShiftType.code == "EARLY_REST"))
        assert employee is not None
        assert early_rest is not None
        employee.can_auto_half_day = False
        setting = session.get(PeriodEmployeeSetting, (simple_period, employee.id))
        assert setting is not None
        setting.holiday_target_units = 20
        session.add(
            ShiftRequest(
                period_id=simple_period,
                employee_id=employee.id,
                target_date=date(2026, 7, 17),
                request_type=RequestType.SHIFT,
                shift_type_id=early_rest.id,
                source="WEEKLY_DEFAULT",
            )
        )
        session.commit()

        context = load_context(session, simple_period)
        precheck = precheck_context(context)

        assert any(
            issue["code"] == "HALF_HOLIDAY_AUTO_DISABLED"
            and issue["employee_id"] == employee.id
            for issue in precheck["issues"]
        )
        assert all(
            warning["code"] != "HALF_HOLIDAY_AUTO_REST_AVAILABLE"
            for warning in precheck["warnings"]
        )


def test_half_holiday_request_limit_is_precheck_error(
    app: Flask, simple_period: str
) -> None:
    with app.app_context():
        session = get_session()
        employee = session.scalar(select(Employee).where(Employee.code == "E01"))
        early_rest = session.scalar(select(ShiftType).where(ShiftType.code == "EARLY_REST"))
        rest_early = session.scalar(select(ShiftType).where(ShiftType.code == "REST_EARLY"))
        assert employee is not None
        assert early_rest is not None
        assert rest_early is not None
        for target_date, shift in [
            (date(2026, 7, 17), early_rest),
            (date(2026, 7, 18), rest_early),
            (date(2026, 7, 19), early_rest),
        ]:
            session.add(
                ShiftRequest(
                    period_id=simple_period,
                    employee_id=employee.id,
                    target_date=target_date,
                    request_type=RequestType.SHIFT,
                    shift_type_id=shift.id,
                    source="TEST",
                )
            )
        session.commit()

        context = load_context(session, simple_period)
        precheck = precheck_context(context)

        assert any(
            issue["code"] == "HALF_HOLIDAY_LIMIT_EXCEEDED"
            and issue["employee_id"] == employee.id
            for issue in precheck["issues"]
        )


def test_initial_post_night_recovery_conflicts(app: Flask, simple_period: str) -> None:
    with app.app_context():
        context = load_context(get_session(), simple_period)
        employee = context.employees[0]
        post = context.shifts_by_code["POST_NIGHT"]
        early = next(s for s in context.shifts if s.category == ShiftCategory.EARLY)
        night = next(s for s in context.shifts if s.category == ShiftCategory.NIGHT)
        for day, shift in zip(context.dates[:3], [post, early, night], strict=True):
            context.requests[employee.id, day] = ShiftRequest(
                period_id=simple_period, employee_id=employee.id, target_date=day,
                request_type=RequestType.SHIFT, shift_type_id=shift.id, source="UI",
            )

        def conflicts():
            return [i for i in precheck_context(context)["warnings"]
                    if i["code"].startswith("START_POST_NIGHT")]

        employee.can_after_night_work = False
        assert conflicts()[0]["code"] == "START_POST_NIGHT_RECOVERY_CONFLICT"
        employee.can_after_night_work = True
        issue = conflicts()[0]
        assert issue["code"] == "START_POST_NIGHT_WORK_REST_CONFLICT"
        assert issue["conflict_date"] == context.dates[2].isoformat()
        assert night.symbol in issue["message"]
        context.requests[employee.id, context.dates[2]].request_type = RequestType.OFF
        assert not conflicts()


def test_night_capacity_excludes_days_with_other_requests(app: Flask, simple_period: str, monkeypatch) -> None:
    from shift_planner.services import precheck

    with app.app_context():
        context = load_context(get_session(), simple_period)
        employee = context.employees[0]
        employee.can_work_night = True
        employee.night_max = 4
        night = next(s for s in context.shifts if s.category == ShiftCategory.NIGHT)
        bounds = {(day, night.id): (1, True) for day in context.dates[:4]}
        monkeypatch.setattr(precheck, "staffing_count_bounds", lambda ctx: bounds)
        for day in context.dates[:-2]:
            context.requests[employee.id, day] = ShiftRequest(
                period_id=simple_period, employee_id=employee.id, target_date=day,
                request_type=RequestType.OFF, source="UI",
            )
        issues = precheck_context(context)["issues"]
        shortage = next(i for i in issues if i["code"] == "NIGHT_MAX_TOTAL_SHORTAGE")
        assert shortage["max_count"] == 2
        assert "少なくとも2回不足" in shortage["message"]


def test_group_floors_by_weekday(client, app, simple_period):
    url = "/api/staffing-group-rules/batch"
    with app.app_context():
        session = get_session()
        ctx = load_context(session, simple_period)
        shift = ctx.shifts_by_code["3_DAY"]
        shift.floor = Floor.COMMON
        sid = shift.id
        other = next(s.id for s in ctx.shifts if s.id != sid)
        emp = ctx.employees[0]
        emp.primary_floor = Floor.FLOOR_4
        emp.can_cross_floor_support = True
        eid = emp.id
        session.commit()
    rows = [dict(name="テスト", scope="WEEKDAY", weekday=d, min_count=1,
                 member_shift_type_ids=[sid], allowed_floors={sid: ["3F", "COMMON"]})
            for d in (2, 5)]
    for invalid in [{other: ["3F"]}, {sid: []}, {sid: ["NONE"]}]:
        assert client.put(url, json={"items": [dict(rows[0], allowed_floors=invalid)]}).status_code == 400
    response = client.put(url, json={"items": rows})
    assert response.status_code == 200, response.json
    assert all(r["allowed_floors"] == rows[0]["allowed_floors"] for r in response.json["items"]
               if r["name"] == "テスト")
    with app.app_context():
        ctx = load_context(get_session(), simple_period)
        emp = next(e for e in ctx.employees if e.id == eid)
        for day in ctx.dates:
            assert _eligible_shift(ctx, emp, day, ctx.shifts_by_id[sid], 5, {}) == (
                day.weekday() not in (2, 5)
            )
        result = solve_context(ctx, phase=5, time_limit_seconds=10, optimize=False)
        assert result.assignments, result.message
        assert not validate_assignment_map(ctx, result.assignments)[0]
        wed = next(d for d in ctx.dates if d.weekday() == 2)
        assert result.assignments[eid, wed] != sid
        assert _eligible_shift(ctx, emp, wed, ctx.shifts_by_id[other], 5, {}) == (
            _eligible_shift(ctx, emp, ctx.dates[0], ctx.shifts_by_id[other], 5, {})
        )
        result.assignments[eid, wed] = sid
        errors, _ = validate_assignment_map(ctx, result.assignments)
        assert any("自動配置対象" in error for error in errors)
        ctx.requests[eid, wed] = ShiftRequest(
            employee_id=eid, target_date=wed, request_type=RequestType.SHIFT,
            shift_type_id=sid, source="UI",
        )
        assert _eligible_shift(ctx, emp, wed, ctx.shifts_by_id[sid], 5, {})
    saved = [r for r in response.json["items"] if r["name"] == "テスト"]
    assert len(saved) == 2
    for row in saved:
        del row["allowed_floors"]
    kept = client.put(url, json={"items": saved})
    assert kept.status_code == 200
    assert all(r["allowed_floors"] for r in kept.json["items"] if r["name"] == "テスト")
    cleared = client.put(url, json={"items": [dict(r, allowed_floors={}) for r in saved]})
    assert cleared.status_code == 200
    assert not any(r["allowed_floors"] for r in cleared.json["items"] if r["name"] == "テスト")
