from __future__ import annotations

from datetime import date
from typing import Any


def validate_staffing_group_relaxations(
    context: Any,
    items: list[Any],
    *,
    allowed_dates: set[date] | None = None,
    metadata_type: str = "staffing_group_relaxation",
) -> tuple[dict[tuple[str, date], int], list[dict[str, Any]], str | None]:
    if not items:
        return {}, [], None
    groups = {(group.rule_id, group.target_date): group for group in context.staffing_groups}
    seen: set[tuple[str, date]] = set()
    relaxation_map: dict[tuple[str, date], int] = {}
    relaxation_items: list[dict[str, Any]] = []
    for item in items:
        key = (item.rule_id, item.target_date)
        if key in seen:
            return {}, [], "同じ勤務グループ緩和が重複しています。"
        seen.add(key)
        if allowed_dates is not None and item.target_date not in allowed_dates:
            return {}, [], "勤務グループ緩和の日付が対象範囲外です。"
        group = groups.get(key)
        if not group:
            return {}, [], "勤務グループ緩和の対象ルールが見つかりません。"
        if group.min_count <= 0:
            return {}, [], "無効な勤務グループは緩和できません。"
        if item.min_count >= group.min_count:
            return {}, [], "勤務グループ緩和は現在の下限人数より小さい値にしてください。"
        member_shifts = [
            context.shifts_by_id[shift_id].symbol
            for shift_id in group.member_shift_type_ids
            if shift_id in context.shifts_by_id
        ]
        relaxation_map[key] = item.min_count
        relaxation_items.append(
            {
                "type": metadata_type,
                "rule_id": item.rule_id,
                "group_name": group.name,
                "target_date": item.target_date.isoformat(),
                "original_min_count": group.min_count,
                "min_count": item.min_count,
                "member_shifts": member_shifts,
            }
        )
    return relaxation_map, relaxation_items, None
