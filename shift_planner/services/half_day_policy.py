from __future__ import annotations

from typing import TYPE_CHECKING

from shift_planner.domain import EmploymentType, RequestType
from shift_planner.models import Employee, ShiftType
from shift_planner.services.restrictions import is_explicit_shift_request
from shift_planner.services.holiday_policy import enforces_holiday_target

if TYPE_CHECKING:
    from shift_planner.services.scheduling_context import SchedulingContext


AUTO_HALF_HOLIDAY_CODES = {
    "EARLY_REST",
    "REST_EARLY",
    "SHIFT_EARLY_REST",
    "SHIFT_REST_EARLY",
}
MAX_HALF_HOLIDAY_ASSIGNMENTS = 2


def is_half_holiday_shift(shift: ShiftType) -> bool:
    return (
        shift.code in AUTO_HALF_HOLIDAY_CODES
        and shift.holiday_units == 1
        and shift.paid_leave_units == 0
    )


def has_period_half_holiday_request(context: SchedulingContext, employee: Employee) -> bool:
    shifts = context.shifts_by_id
    return any(
        employee_id == employee.id
        and context.period.start_date <= target_date <= context.period.end_date
        and employee.is_available(target_date)
        and is_explicit_shift_request(request)
        and (shift := shifts.get(request.shift_type_id)) is not None
        and is_half_holiday_shift(shift)
        for (employee_id, target_date), request in context.requests.items()
    )


def can_auto_half_holiday(context: SchedulingContext, employee: Employee) -> bool:
    if not enforces_holiday_target(employee):
        return False
    return employee.can_auto_half_day or (
        employee.employment_type == EmploymentType.FULL_TIME
        and has_period_half_holiday_request(context, employee)
    )


def auto_half_holiday_limit(
    context: SchedulingContext,
    employee: Employee,
    holiday_target_units: int | None = None,
) -> int:
    if not enforces_holiday_target(employee):
        return 0
    if employee.can_auto_half_day:
        return MAX_HALF_HOLIDAY_ASSIGNMENTS
    if not can_auto_half_holiday(context, employee):
        return 0
    if holiday_target_units is None:
        holiday_target_units = context.holiday_target_overrides.get(
            employee.id, context.settings[employee.id].holiday_target_units
        )
    shifts = context.shifts_by_id
    fixed_units = {}
    for key, request in context.requests.items():
        if key[0] != employee.id:
            continue
        if request.request_type == RequestType.OFF:
            fixed_units[key] = 2
        elif request.request_type == RequestType.SHIFT:
            shift = shifts.get(request.shift_type_id)
            if shift:
                fixed_units[key] = shift.holiday_units
    for key, shift_id in context.fixed_assignments.items():
        if key[0] == employee.id and shift_id in shifts:
            fixed_units[key] = shifts[shift_id].holiday_units
    # A period-only exception may correct parity, never add optional half days.
    return (holiday_target_units - sum(fixed_units.values())) % 2
