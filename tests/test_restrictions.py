from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from shift_planner.domain import EmploymentType, Floor, ShiftCategory
from shift_planner.models import Employee, ShiftType
from shift_planner.services.request_day_shifts import FULL_TIME_REQUEST_DAY_CODE
from shift_planner.services.restrictions import (
    is_shift_allowed,
    shift_ban_reasons,
    shift_restriction_reasons,
)


def _employee() -> Employee:
    return Employee(
        id="employee-1",
        code="E001",
        name="制約テスト職員",
        employment_type=EmploymentType.FULL_TIME,
        primary_floor=Floor.COMMON,
        active=True,
        display_order=10,
        hired_on=None,
        retired_on=None,
        leave_started_on=None,
        leave_ended_on=None,
        max_consecutive_days=None,
        night_min=0,
        night_target=0,
        night_max=0,
        can_work_night=False,
        can_be_night_leader=False,
        can_after_night_work=False,
        can_extra_early=False,
        extra_early_max=1,
        can_cross_floor_support=False,
        default_holiday_target_units=0,
        default_paid_leave_target_units=0,
    )


def _shift(
    shift_id: str,
    category: ShiftCategory,
    *,
    counts_as_work_day: bool,
) -> ShiftType:
    return ShiftType(
        id=shift_id,
        code=shift_id,
        name=shift_id,
        symbol=shift_id,
        category=category,
        floor=Floor.COMMON,
        active=True,
        display_order=10,
        staffing_credit_shift_id=None,
        holiday_units=0,
        paid_leave_units=0,
        counts_as_work_day=counts_as_work_day,
        counts_toward_staffing=counts_as_work_day,
        requires_one_staffing=False,
        allow_without_staffing_rule=False,
        request_only=False,
        part_time_only=False,
        is_night_leader=False,
        successor_day1_id=None,
        successor_day2_id=None,
        color_class="",
    )


def _context(*allowed_shift_ids: str) -> SimpleNamespace:
    return SimpleNamespace(
        shift_bans=set(),
        category_bans=set(),
        weekday_bans=set(),
        weekday_category_bans=set(),
        shift_allow_lists={("employee-1", shift_id) for shift_id in allowed_shift_ids},
        shift_allow_lists_by_employee={
            "employee-1": set(allowed_shift_ids)
        }
        if allowed_shift_ids
        else {},
    )


def test_shift_allow_list_limits_only_work_day_shifts() -> None:
    employee = _employee()
    allowed = _shift("F", ShiftCategory.DAY, counts_as_work_day=True)
    other_work = _shift("DAY", ShiftCategory.DAY, counts_as_work_day=True)
    rest = _shift("REST", ShiftCategory.REST, counts_as_work_day=False)
    paid = _shift("PAID", ShiftCategory.PAID_LEAVE, counts_as_work_day=False)
    post_night = _shift("POST", ShiftCategory.POST_NIGHT, counts_as_work_day=False)
    context = _context("F")
    target_date = date(2026, 7, 1)

    assert is_shift_allowed(context, employee, target_date, allowed)
    assert not is_shift_allowed(context, employee, target_date, other_work)
    assert is_shift_allowed(context, employee, target_date, rest)
    assert is_shift_allowed(context, employee, target_date, paid)
    assert is_shift_allowed(context, employee, target_date, post_night)


def test_empty_shift_allow_list_does_not_restrict_work_day_shifts() -> None:
    employee = _employee()
    work = _shift("DAY", ShiftCategory.DAY, counts_as_work_day=True)

    assert is_shift_allowed(_context(), employee, date(2026, 7, 1), work)


def test_explicit_request_can_ignore_only_floor_restriction() -> None:
    employee = _employee()
    employee.primary_floor = Floor.FLOOR_3
    other_floor = _shift("4_DAY", ShiftCategory.DAY, counts_as_work_day=True)
    other_floor.floor = Floor.FLOOR_4
    target_date = date(2026, 7, 1)
    context = _context()

    assert not is_shift_allowed(context, employee, target_date, other_floor)
    assert not is_shift_allowed(
        context,
        employee,
        target_date,
        other_floor,
        request_mode=True,
    )
    assert is_shift_allowed(
        context,
        employee,
        target_date,
        other_floor,
        request_mode=True,
        ignore_floor_restriction=True,
    )

    employee.can_work_night = False
    other_floor.category = ShiftCategory.NIGHT
    reasons = shift_restriction_reasons(
        context,
        employee,
        target_date,
        other_floor,
        request_mode=True,
        ignore_floor_restriction=True,
    )
    assert [item.code for item in reasons] == ["NIGHT_NOT_ALLOWED"]


def test_full_time_request_day_shift_rejects_part_time_employee() -> None:
    full_time_employee = _employee()
    part_time_employee = _employee()
    part_time_employee.employment_type = EmploymentType.PART_TIME
    shift = _shift(FULL_TIME_REQUEST_DAY_CODE, ShiftCategory.DAY, counts_as_work_day=True)
    shift.code = FULL_TIME_REQUEST_DAY_CODE
    shift.symbol = "○"
    shift.request_only = True
    shift.counts_toward_staffing = False

    assert is_shift_allowed(_context(), full_time_employee, date(2026, 7, 1), shift)
    assert not is_shift_allowed(_context(), part_time_employee, date(2026, 7, 1), shift)


def test_weekday_category_ban_has_specific_japanese_reason() -> None:
    employee = _employee()
    employee.can_work_night = True
    shift = _shift("4_NIGHT", ShiftCategory.NIGHT, counts_as_work_day=True)
    shift.symbol = "4夜"
    context = _context()
    context.weekday_category_bans = {
        (employee.id, 1, 1, ShiftCategory.NIGHT),
    }
    target_date = date(2026, 9, 1)

    reasons = shift_ban_reasons(context, employee.id, target_date, shift)

    assert [item.reason for item in reasons] == ["第1火曜の夜勤禁止"]
    assert not is_shift_allowed(context, employee, target_date, shift, request_mode=True)
    assert is_shift_allowed(
        context,
        employee,
        target_date,
        shift,
        request_mode=True,
        ignore_employee_bans=True,
    )


def test_request_override_does_not_ignore_night_permission() -> None:
    employee = _employee()
    shift = _shift("4_NIGHT", ShiftCategory.NIGHT, counts_as_work_day=True)
    shift.symbol = "4夜"

    reasons = shift_restriction_reasons(
        _context(),
        employee,
        date(2026, 9, 1),
        shift,
        request_mode=True,
        ignore_employee_bans=True,
    )

    assert any(item.code == "NIGHT_NOT_ALLOWED" for item in reasons)
