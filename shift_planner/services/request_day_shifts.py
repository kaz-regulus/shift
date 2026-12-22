from __future__ import annotations

from shift_planner.domain import EmploymentType, RequestType
from shift_planner.models import Employee, ShiftRequest, ShiftType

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


def is_weekday_default_shift_request(
    request: ShiftRequest | None, shift_id: str | None = None
) -> bool:
    return bool(
        request
        and request.source == "PART_DEFAULT"
        and request.request_type == RequestType.SHIFT
        and request.shift_type_id
        and (shift_id is None or request.shift_type_id == shift_id)
    )
