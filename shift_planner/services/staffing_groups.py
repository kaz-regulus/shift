from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from shift_planner.domain import RuleScope
from shift_planner.models import (
    ShiftType,
    StaffingGroupRule,
    StaffingGroupRuleMember,
)


DEFAULT_EARLY_GROUP_MEMBER_CODES = (
    "SHIFT_EARLY_COMMON",
    "SHIFT_18",
    "SHIFT_EARLY_REST",
    "SHIFT_EARLY_PAID_LEAVE",
)

DEFAULT_EARLY_GROUPS = (
    ("早出グループ 月曜 4名以上", 0, 4),
    ("早出グループ 木曜 4名以上", 3, 4),
    ("早出グループ 火曜 3名以上", 1, 3),
    ("早出グループ 金曜 3名以上", 4, 3),
)


def ensure_default_staffing_group_rules(session: Session) -> list[StaffingGroupRule]:
    shifts = session.scalars(
        select(ShiftType).where(ShiftType.code.in_(DEFAULT_EARLY_GROUP_MEMBER_CODES))
    ).all()
    by_code = {shift.code: shift for shift in shifts}
    if set(DEFAULT_EARLY_GROUP_MEMBER_CODES) - set(by_code):
        return []

    existing = {
        rule.name: rule
        for rule in session.scalars(
            select(StaffingGroupRule)
            .where(
                StaffingGroupRule.name.in_([name for name, _weekday, _count in DEFAULT_EARLY_GROUPS])
            )
            .options(selectinload(StaffingGroupRule.members))
        ).all()
    }
    created_or_existing: list[StaffingGroupRule] = []
    member_ids = [by_code[code].id for code in DEFAULT_EARLY_GROUP_MEMBER_CODES]
    for name, weekday, min_count in DEFAULT_EARLY_GROUPS:
        rule = existing.get(name)
        if rule is None:
            rule = StaffingGroupRule(
                name=name,
                scope=RuleScope.WEEKDAY,
                weekday=weekday,
                target_date=None,
                min_count=min_count,
                active=True,
            )
            rule.members = [
                StaffingGroupRuleMember(shift_type_id=shift_id) for shift_id in member_ids
            ]
            session.add(rule)
        else:
            rule.scope = RuleScope.WEEKDAY
            rule.weekday = weekday
            rule.target_date = None
            rule.min_count = min_count
            rule.active = True
            rule.members = [
                StaffingGroupRuleMember(shift_type_id=shift_id) for shift_id in member_ids
            ]
        created_or_existing.append(rule)
    return created_or_existing
