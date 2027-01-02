import hashlib
import json
from datetime import date

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from shift_planner.models import SchedulePeriod, ShiftType, StaffingException, StaffingGroupRule
from shift_planner.services.scheduling_context import (
    date_range,
    is_part_replacement_shift,
    resolve_staffing_group_rules,
)


def _choices(session: Session, period: SchedulePeriod) -> dict:
    shifts = list(session.scalars(
        select(ShiftType).where(ShiftType.active).order_by(ShiftType.display_order, ShiftType.id)
    ))
    sources = {}
    active_ids = {shift.id for shift in shifts}
    for shift in shifts:
        credited = shift.credited_shift_id()
        if credited in active_ids:
            sources.setdefault(credited, []).append(shift)

    options = []
    for shift in shifts:
        if shift.id not in sources:
            continue
        label = f"{shift.symbol} {shift.name}"
        aliases = [f"{item.symbol} {item.name}" for item in sources[shift.id] if item.id != shift.id]
        if aliases:
            label += f"（算入元：{'、'.join(aliases)}）"
        normal = "1名" if shift.requires_one_staffing else "自動"
        if any(is_part_replacement_shift(item) for item in sources[shift.id]):
            normal = "自動"
        options.append({"id": shift.id, "label": label, "normal": normal})

    rules = list(session.scalars(
        select(StaffingGroupRule).options(selectinload(StaffingGroupRule.members))
        .order_by(StaffingGroupRule.name, StaffingGroupRule.id)
    ))
    groups, _ = resolve_staffing_group_rules(
        rules, date_range(period.start_date, period.end_date), shifts
    )
    rules_by_id = {rule.id: rule for rule in rules}
    symbols = {s.id: s.symbol for s in shifts}
    by_id = {}
    for group in groups:
        option = by_id.setdefault(group.rule_id, {
            "id": group.rule_id, "label": group.name,
            "normal": f"最低{group.min_count}名", "dates": [],
            "min_count": group.min_count, "scope": rules_by_id[group.rule_id].scope.value,
            "members": {sid: symbols[sid] for sid in group.member_shift_type_ids},
        })
        option["dates"].append(group.target_date.isoformat())
    return {"shifts": options, "groups": list(by_id.values())}


def snapshot(session: Session, period: SchedulePeriod) -> dict:
    rows = session.scalars(
        select(StaffingException).where(StaffingException.period_id == period.id)
        .order_by(StaffingException.target_date, StaffingException.shift_type_id,
                  StaffingException.group_rule_id)
    ).all()
    items = [
        {"target_date": row.target_date.isoformat(), "shift_type_id": row.shift_type_id,
         "group_rule_id": row.group_rule_id, "count": row.count}
        for row in rows
    ]
    choices = _choices(session, period)
    state = [period.id, period.start_date.isoformat(), period.end_date.isoformat(),
             choices, items, [row.id for row in rows]]
    revision = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    return {"items": items, "choices": choices, "revision": revision}


def replace_items(session: Session, period: SchedulePeriod, items: list, choices: dict) -> None:
    shifts = {item["id"] for item in choices["shifts"]}
    groups = {item["id"]: set(item["dates"]) for item in choices["groups"]}
    seen = set()
    rows = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict) or set(item) != {
            "target_date", "shift_type_id", "group_rule_id", "count"
        }:
            raise ValueError(f"{index}行目：日付別例外の項目が不正です")
        raw = item["target_date"]
        try:
            day = date.fromisoformat(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{index}行目：日付はYYYY-MM-DDで指定してください") from None
        if raw != day.isoformat() or not period.start_date <= day <= period.end_date:
            raise ValueError(f"{index}行目：対象期間内の日付をYYYY-MM-DDで指定してください")
        shift, group, count = item["shift_type_id"], item["group_rule_id"], item["count"]
        if (shift is None) == (group is None) or not isinstance(
            shift if group is None else group, str
        ):
            raise ValueError(f"{raw}：勤務区分か勤務グループを1つだけ指定してください")
        if shift is not None and shift not in shifts:
            raise ValueError(f"{raw}：使用可能な人数算入先ではありません。再設定または削除してください")
        if group is not None and raw not in groups.get(group, ()):
            raise ValueError(f"{raw}：グループが未登録・使用停止または適用日外です。再設定または削除してください")
        minimum = 0 if group is not None else 1
        if count is not None and (type(count) is not int or not minimum <= count <= 9999):
            raise ValueError(f"{raw}：人数は{minimum}～9999の整数で指定してください")
        key = (day, shift, group)
        if key in seen:
            raise ValueError(f"{raw}：同一対象が重複しています。既存行を編集してください")
        seen.add(key)
        rows.append(StaffingException(period_id=period.id, target_date=day,
                                      shift_type_id=shift, group_rule_id=group, count=count))

    session.execute(delete(StaffingException).where(StaffingException.period_id == period.id))
    session.add_all(rows)
    session.flush()
