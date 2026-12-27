from types import SimpleNamespace

import pytest

from shift_planner.db import get_session
from shift_planner.domain import AssignmentSource, Floor, RequestType
from shift_planner.models import ScheduleVersion, ShiftRequest, StaffingException
from shift_planner.services import validator
from shift_planner.services.scheduling_context import load_context
from shift_planner.services.solver import generate_schedule


@pytest.fixture
def schedule(app, simple_period):
    with app.app_context():
        session = get_session()
        result = generate_schedule(simple_period, time_limit_seconds=20)
        version = session.get(ScheduleVersion, result["version"]["id"])
        context = load_context(session, simple_period)
        day = context.dates[0]
        shift = context.shifts_by_code["3_DAY"]
        row = next(
            item for item in version.assignments
            if item.target_date == day and item.shift_type_id == shift.id
        )
        assignments = {
            (item.employee_id, item.target_date): item.shift_type_id
            for item in version.assignments
        }
        yield context, version, row, assignments


def test_saved_fixed_source_alone_does_not_authorize_disabled_shift(schedule):
    context, version, row, assignments = schedule
    session = get_session()
    session.add(StaffingException(
        period_id=version.period_id, target_date=row.target_date,
        shift_type_id=row.shift_type_id, count=None,
    ))
    row.source = AssignmentSource.FIXED
    row.is_manual_fixed = True
    session.commit()
    assert validator.validate_version(version.id) == []
    row.is_manual_fixed = False
    session.commit()
    assert any("無効な勤務区分" in error for error in validator.validate_version(version.id))


def test_fixed_excess_and_shortfall(schedule):
    from shift_planner.services.staffing_overrides import schedule_warnings

    context, _, row, assignments = schedule
    day, shift_id = row.target_date, row.shift_type_id
    keys = [(employee.id, day) for employee in context.employees]
    context.fixed_assignments = dict.fromkeys(keys, shift_id)
    context.manual_fixed_assignments = set(keys)
    assignments.update(context.fixed_assignments)
    errors, warnings = validator.validate_assignment_map(context, assignments)
    assert not any("勤務区分" in error for error in errors)
    expected = schedule_warnings(context)
    assert expected and all(item in warnings for item in expected)
    context.manual_fixed_assignments.remove(keys[0])
    errors, _ = validator.validate_assignment_map(context, assignments)
    assert any("必要1名、実配置2名" in error for error in errors)
    context.staffing_exceptions[day, shift_id] = 3
    errors, _ = validator.validate_assignment_map(context, assignments)
    assert any("必要3名、実配置2名" in error for error in errors)
    context.staffing_exceptions[day, shift_id] = None
    context.employees[0].excluded_from_staffing_count = True
    errors, _ = validator.validate_assignment_map(context, assignments)
    assert any("無効な勤務区分" in error for error in errors)


@pytest.mark.parametrize("source", ["UI", "EXCEL", "PART_DEFAULT", "WEEKLY_DEFAULT"])
def test_disabled_shift_keeps_effective_request(schedule, source):
    context, _, row, assignments = schedule
    day, shift_id = row.target_date, row.shift_type_id
    context.staffing_exceptions[day, shift_id] = None
    context.requests[row.employee_id, day] = ShiftRequest(
        period_id=context.period.id, employee_id=row.employee_id, target_date=day,
        request_type=RequestType.SHIFT, shift_type_id=shift_id, source=source,
    )
    errors, warnings = validator.validate_assignment_map(context, assignments)
    assert errors == []
    assert any(item["code"] == "FIXED_STAFFING_EXCESS" for item in warnings)


def test_relief_override_floor_coverage(schedule, monkeypatch):
    context, _, row, assignments = schedule
    day, shift_id = row.target_date, row.shift_type_id
    sources = [
        SimpleNamespace(target_date=day, replacement_shift_type_id=shift_id, marker=marker)
        for marker in ("3", "4")
    ]
    monkeypatch.setattr(validator, "part_replacement_sources", lambda _: sources)
    worker = next(e for e in context.employees if e.id == row.employee_id)

    def relief_errors(count):
        context.staffing_exceptions[day, shift_id] = count
        errors, _ = validator.validate_assignment_map(context, assignments)
        return [error for error in errors if "遅F補充" in error]

    for floor in (Floor.FLOOR_3, Floor.FLOOR_4, Floor.COMMON):
        worker.primary_floor = floor
        assert not relief_errors(1)
    assert relief_errors(2)
    assert not relief_errors(None)
    sources.pop()
    worker.primary_floor = Floor.FLOOR_4
    assert relief_errors(1)
