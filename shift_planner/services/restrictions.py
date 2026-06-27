from __future__ import annotations

from datetime import date
from typing import Any

from shift_planner.domain import EmploymentType, Floor, ShiftCategory
from shift_planner.models import Employee, ShiftType
from shift_planner.services.request_day_shifts import is_request_day_shift_allowed
from shift_planner.services.shift_helpers import is_extra_early_shift

SYSTEM_CATEGORIES = {
    ShiftCategory.POST_NIGHT,
    ShiftCategory.REST,
    ShiftCategory.PAID_LEAVE,
}


def nth_weekday_in_month(target_date: date) -> int:
    return ((target_date.day - 1) // 7) + 1


def is_shift_banned(context: Any, employee_id: str, target_date: date, shift: ShiftType) -> bool:
    shift_id = shift.id
    if (employee_id, shift_id) in context.shift_bans:
        return True
    if (employee_id, shift.category) in getattr(context, "category_bans", set()):
        return True
    nth = nth_weekday_in_month(target_date)
    return (
        (employee_id, 0, target_date.weekday(), shift_id) in context.weekday_bans
        or (employee_id, nth, target_date.weekday(), shift_id) in context.weekday_bans
        or (employee_id, 0, target_date.weekday(), shift.category)
        in getattr(context, "weekday_category_bans", set())
        or (employee_id, nth, target_date.weekday(), shift.category)
        in getattr(context, "weekday_category_bans", set())
    )


def is_outside_shift_allow_list(context: Any, employee_id: str, shift: ShiftType) -> bool:
    if not shift.counts_as_work_day:
        return False
    allowed_shift_ids = getattr(context, "shift_allow_lists_by_employee", {}).get(
        employee_id, set()
    )
    return bool(allowed_shift_ids) and shift.id not in allowed_shift_ids


def shift_matches_target(
    shift: ShiftType,
    shift_id: str | None,
    category: ShiftCategory | None,
) -> bool:
    if shift_id is not None:
        return shift.id == shift_id
    return category is not None and shift.category == category


def is_sequence_banned(
    context: Any,
    employee_id: str,
    preceding_shift: ShiftType,
    following_shift: ShiftType,
) -> bool:
    if (employee_id, preceding_shift.id, following_shift.id) in context.sequence_bans:
        return True
    for (
        ban_employee_id,
        preceding_shift_id,
        preceding_category,
        following_shift_id,
        following_category,
    ) in getattr(context, "category_sequence_bans", set()):
        if ban_employee_id != employee_id:
            continue
        if not shift_matches_target(
            preceding_shift,
            preceding_shift_id,
            preceding_category,
        ):
            continue
        if shift_matches_target(following_shift, following_shift_id, following_category):
            return True
    return False


def is_floor_allowed(
    employee: Employee,
    shift: ShiftType,
    *,
    phase: int = 1,
    request_mode: bool = False,
) -> bool:
    if shift.floor in {Floor.NONE, Floor.COMMON}:
        return True
    if employee.primary_floor == Floor.COMMON:
        return True
    if employee.primary_floor == shift.floor:
        return True
    if request_mode:
        return False
    return phase >= 3 and employee.can_cross_floor_support


def is_shift_allowed(
    context: Any,
    employee: Employee,
    target_date: date,
    shift: ShiftType,
    *,
    phase: int = 1,
    request_mode: bool = False,
) -> bool:
    if shift.category == ShiftCategory.ABSENCE:
        return False
    if is_shift_banned(context, employee.id, target_date, shift):
        return False
    if shift.category in SYSTEM_CATEGORIES:
        return True
    if is_outside_shift_allow_list(context, employee.id, shift):
        return False
    if shift.part_time_only and employee.employment_type != EmploymentType.PART_TIME:
        return False
    if not is_request_day_shift_allowed(employee, shift):
        return False
    if is_extra_early_shift(shift) and not employee.can_extra_early:
        return False
    if shift.category == ShiftCategory.NIGHT:
        if not employee.can_work_night:
            return False
        if shift.is_night_leader and not employee.can_be_night_leader:
            return False
    return is_floor_allowed(employee, shift, phase=phase, request_mode=request_mode)
