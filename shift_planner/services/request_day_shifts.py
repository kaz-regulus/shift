from __future__ import annotations

from shift_planner.domain import EmploymentType
from shift_planner.models import Employee, ShiftType

FULL_TIME_REQUEST_DAY_CODE = "FULL_TIME_REQUEST_DAY"
PART_TIME_REQUEST_DAY_CODE = "PART_TIME_REQUEST_DAY"


def is_full_time_request_day_shift(shift: ShiftType) -> bool:
    return shift.code == FULL_TIME_REQUEST_DAY_CODE or shift.symbol == "○"


def is_request_day_shift_allowed(employee: Employee, shift: ShiftType) -> bool:
    if is_full_time_request_day_shift(shift):
        return employee.employment_type == EmploymentType.FULL_TIME
    return True


def is_full_time_request_day_allowed_by_default(context, employee: Employee, shift: ShiftType) -> bool:
    if not is_full_time_request_day_shift(shift):
        return False
    if employee.employment_type != EmploymentType.FULL_TIME:
        return False
    allowed_shift_ids = getattr(context, "shift_allow_lists_by_employee", {}).get(
        employee.id, set()
    )
    return shift.id in allowed_shift_ids
