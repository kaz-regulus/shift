from __future__ import annotations

from datetime import date

from shift_planner.domain import Floor, RuleScope, ShiftCategory
from shift_planner.models import ShiftType, StaffingGroupRule, StaffingGroupRuleMember, StaffingRule
from shift_planner.services.scheduling_context import (
    resolve_staffing_group_rules,
    resolve_staffing_rules,
)


def test_staffing_precedence() -> None:
    shift_id = "shift"
    rules = [
        StaffingRule(
            name="標準",
            shift_type_id=shift_id,
            scope=RuleScope.STANDARD,
            required_count=1,
        ),
        StaffingRule(
            name="月曜",
            shift_type_id=shift_id,
            scope=RuleScope.WEEKDAY,
            weekday=0,
            required_count=2,
        ),
        StaffingRule(
            name="特定日",
            shift_type_id=shift_id,
            scope=RuleScope.DATE,
            target_date=date(2026, 7, 20),
            required_count=3,
        ),
    ]
    resolved, errors = resolve_staffing_rules(
        rules,
        [date(2026, 7, 19), date(2026, 7, 20), date(2026, 7, 21)],
        set(),
    )
    assert not errors
    assert resolved[(date(2026, 7, 19), shift_id)] == 1
    assert resolved[(date(2026, 7, 20), shift_id)] == 3
    assert resolved[(date(2026, 7, 21), shift_id)] == 1


def test_duplicate_same_priority_is_error() -> None:
    rules = [
        StaffingRule(
            name="標準1",
            shift_type_id="shift",
            scope=RuleScope.STANDARD,
            required_count=1,
        ),
        StaffingRule(
            name="標準2",
            shift_type_id="shift",
            scope=RuleScope.STANDARD,
            required_count=1,
        ),
    ]
    _, errors = resolve_staffing_rules(rules, [date(2026, 7, 16)], set())
    assert errors


def test_shift_type_requires_one_staffing_when_no_rule_exists() -> None:
    shift = ShiftType(
        id="shift-required",
        code="REQ",
        name="必須",
        symbol="必",
        floor=Floor.COMMON,
        category=ShiftCategory.DAY,
        requires_one_staffing=True,
    )

    resolved, errors = resolve_staffing_rules([], [date(2026, 7, 16)], [shift])

    assert not errors
    assert resolved[(date(2026, 7, 16), "shift-required")] == 1


def test_staffing_group_weekday_rule_resolves_to_matching_dates() -> None:
    shift = ShiftType(
        id="free-early",
        code="FREE_EARLY",
        name="早",
        symbol="早",
        floor=Floor.COMMON,
        category=ShiftCategory.EARLY,
    )
    rule = StaffingGroupRule(
        id="group-1",
        name="早出グループ",
        scope=RuleScope.WEEKDAY,
        weekday=0,
        min_count=4,
        active=True,
    )
    rule.members = [StaffingGroupRuleMember(shift_type_id=shift.id)]

    resolved, errors = resolve_staffing_group_rules(
        [rule],
        [date(2026, 7, 19), date(2026, 7, 20), date(2026, 7, 21)],
        [shift],
    )

    assert not errors
    assert [(item.target_date, item.min_count, item.member_shift_type_ids) for item in resolved] == [
        (date(2026, 7, 20), 4, ("free-early",))
    ]
