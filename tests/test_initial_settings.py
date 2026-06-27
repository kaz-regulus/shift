from __future__ import annotations

from sqlalchemy import func, select

from shift_planner.db import get_session
from shift_planner.domain import EmploymentType, Floor, RequestType, RuleScope, ShiftCategory
from shift_planner.models import (
    Employee,
    EmployeePartNthWeekdayDefault,
    EmployeePartWeeklyDefault,
    EmployeeShiftCategoryBan,
    EmployeeShiftCategorySequenceBan,
    EmployeeWeekdayShiftCategoryBan,
    StaffingGroupRule,
)
from shift_planner.services.initial_settings import (
    ParsedCategorySequenceBan,
    ParsedInitialSettings,
    ParsedStaffingGroupRule,
    apply_initial_settings,
)


def test_initial_settings_restore_extended_restrictions_defaults_and_groups(app) -> None:
    parsed = ParsedInitialSettings(
        employees=[
            {
                "id": "EMP_EXT",
                "code": "EMP_EXT",
                "name": "拡張設定職員",
                "employment_type": EmploymentType.FULL_TIME,
                "primary_floor": Floor.FLOOR_3,
                "active": True,
                "display_order": 10,
                "night_min": 0,
                "night_target": 0,
                "night_max": 0,
                "can_work_night": False,
                "can_be_night_leader": False,
                "can_after_night_work": False,
                "can_extra_early": True,
                "extra_early_max": 1,
                "can_auto_half_day": False,
                "can_cross_floor_support": True,
                "default_holiday_target_units": 18,
                "default_paid_leave_target_units": 2,
            }
        ],
        shifts=[
            {
                "code": "SHIFT_REST",
                "name": "公休",
                "symbol": "休",
                "floor": Floor.NONE,
                "category": ShiftCategory.REST,
                "active": True,
                "display_order": 10,
                "holiday_units": 2,
                "paid_leave_units": 0,
                "counts_as_work_day": False,
                "counts_toward_staffing": False,
                "requires_one_staffing": False,
                "allow_without_staffing_rule": False,
                "request_only": False,
                "part_time_only": False,
                "is_night_leader": False,
                "color_class": "shift-rest",
            },
            {
                "code": "SHIFT_DAY",
                "name": "日勤",
                "symbol": "△",
                "floor": Floor.FLOOR_3,
                "category": ShiftCategory.DAY,
                "active": True,
                "display_order": 20,
                "holiday_units": 0,
                "paid_leave_units": 0,
                "counts_as_work_day": True,
                "counts_toward_staffing": True,
                "requires_one_staffing": False,
                "allow_without_staffing_rule": False,
                "request_only": False,
                "part_time_only": False,
                "is_night_leader": False,
                "color_class": "shift-day",
            },
            {
                "code": "SHIFT_EARLY",
                "name": "早出",
                "symbol": "早",
                "floor": Floor.COMMON,
                "category": ShiftCategory.EARLY,
                "active": True,
                "display_order": 30,
                "holiday_units": 0,
                "paid_leave_units": 0,
                "counts_as_work_day": True,
                "counts_toward_staffing": True,
                "requires_one_staffing": False,
                "allow_without_staffing_rule": True,
                "request_only": False,
                "part_time_only": False,
                "is_night_leader": False,
                "color_class": "shift-early",
            },
        ],
        shift_bans=[],
        weekday_bans=[],
        sequence_bans=[],
        part_defaults=[("EMP_EXT", 0, RequestType.OFF, None)],
        shift_category_bans=[("EMP_EXT", ShiftCategory.LATE)],
        weekday_category_bans=[("EMP_EXT", 2, 4, ShiftCategory.NIGHT)],
        category_sequence_bans=[
            ParsedCategorySequenceBan(
                employee_id="EMP_EXT",
                preceding_shift_type_id=None,
                preceding_category=ShiftCategory.NIGHT,
                following_shift_type_id="SHIFT_DAY",
                following_category=None,
            )
        ],
        part_nth_defaults=[("EMP_EXT", 3, 2, RequestType.SHIFT, "SHIFT_EARLY")],
        staffing_group_rules=[
            ParsedStaffingGroupRule(
                id="GROUP_EXT",
                name="早出グループ",
                scope=RuleScope.WEEKDAY,
                weekday=0,
                target_date=None,
                min_count=2,
                active=True,
                member_shift_type_ids=["SHIFT_EARLY"],
            )
        ],
    )

    with app.app_context():
        session = get_session()
        apply_initial_settings(session, parsed, backup_reason="before-extended-initial-test")

        employee = session.get(Employee, "EMP_EXT")
        assert employee is not None
        assert employee.can_auto_half_day is False
        assert session.scalar(select(func.count(EmployeeShiftCategoryBan.employee_id))) == 1
        assert session.scalar(select(func.count(EmployeeWeekdayShiftCategoryBan.id))) == 1
        assert session.scalar(select(func.count(EmployeeShiftCategorySequenceBan.id))) == 1
        assert session.scalar(select(func.count(EmployeePartWeeklyDefault.employee_id))) == 1
        assert session.scalar(select(func.count(EmployeePartNthWeekdayDefault.employee_id))) == 1

        group = session.get(StaffingGroupRule, "GROUP_EXT")
        assert group is not None
        assert group.min_count == 2
        assert [member.shift_type_id for member in group.members] == ["SHIFT_EARLY"]
