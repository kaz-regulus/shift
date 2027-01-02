"""生成時の保存条件と、その実行だけの固定・緩和を分離する。"""

import json
from typing import Any

FIELDS = {
    "start_date": "開始日",
    "end_date": "終了日",
    "default_max_consecutive_days": "標準連勤上限",
    "default_holiday_target_units": "標準公休単位",
    "default_paid_leave_target_units": "標準有休単位",
    "employment_type": "雇用形態",
    "primary_floor": "所属階",
    "active": "有効",
    "hired_on": "入職日",
    "retired_on": "退職日",
    "max_consecutive_days": "連勤上限",
    "night_min": "夜勤下限",
    "night_target": "夜勤目標",
    "night_max": "夜勤上限",
    "can_work_night": "夜勤可",
    "can_be_night_leader": "夜勤リーダー可",
    "can_after_night_work": "夜勤明け勤務可",
    "can_extra_early": "追加早番可",
    "extra_early_max": "追加早番上限",
    "can_auto_half_day": "自動半日可",
    "can_cross_floor_support": "他階応援可",
    "excluded_from_staffing_count": "人数算定除外",
    "ignore_holiday_target": "公休目標除外",
    "holiday": "公休単位",
    "paid": "有休単位",
    "max": "期間連勤上限",
    "floor": "階",
    "category": "分類",
    "code": "コード",
    "staffing_credit_shift_id": "人数算入先",
    "holiday_units": "公休単位",
    "paid_leave_units": "有休単位",
    "counts_as_work_day": "勤務日算入",
    "counts_toward_staffing": "人数算入",
    "requires_one_staffing": "必要人数1名",
    "allow_without_staffing_rule": "人数指定なし可",
    "request_only": "希望限定",
    "part_time_only": "パート限定",
    "is_night_leader": "夜勤リーダー",
    "successor_day1_id": "翌日勤務",
    "successor_day2_id": "翌々日勤務",
}
# キー列数が0の集合は行全体を識別子として扱う。
ROWS = {
    "staffing": ("必要人数", 2),
    "shift_bans": ("禁止勤務", 0),
    "shift_allow_lists": ("許可勤務", 0),
    "category_bans": ("禁止分類", 0),
    "sequence_bans": ("禁止連続勤務", 0),
    "category_sequence_bans": ("禁止連続分類", 0),
    "weekday_bans": ("曜日別禁止勤務", 0),
    "weekday_category_bans": ("曜日別禁止分類", 0),
    "part_weekly_defaults": ("曜日既定", 2),
    "part_nth_weekday_defaults": ("週別曜日既定", 3),
    "part_default_suppressions": ("既定解除", 0),
    "part_patterns": ("パート勤務", 2),
    "previous_assignments": ("繰越勤務", 2),
    "external_leaders": ("外部リーダー", 0),
}
OPTIONS = ("fixed", "manual_fixed", "holiday_target_overrides", "staffing_group_relaxations")


def build_snapshot(data: dict[str, Any]) -> dict[str, Any]:
    rows: dict[str, list[str]] = {}
    names = {e["id"]: e["name"] for e in data["employees"]}
    names.update({s["id"]: f"{s['symbol']} ({s['code']})" for s in data["shifts"]})

    def show(value: Any) -> str:
        if isinstance(value, bool):
            return "あり" if value else "なし"
        if value is None:
            return "未設定"
        return names.get(str(value), str(value))

    def put(section: str, keys: tuple, label: str, *values: Any) -> None:
        key = json.dumps([section, *keys], ensure_ascii=False)
        rows[key] = [label, " / ".join(map(show, values))]

    for section, title, items in (
        ("period", "期間", [data["period"]]),
        ("employees", "職員", data["employees"]),
        ("shifts", "勤務区分", data["shifts"]),
        ("settings", "期間設定", data["settings"]),
    ):
        for item in items:
            uid = item.get("employee_id", item.get("id"))
            subject = "" if section == "period" else show(uid)
            for field, value in item.items():
                if field in FIELDS:
                    put(section, (uid, field), f"{title} {subject} {FIELDS[field]}", value)

    for req in data["requests"]:
        emp, day = req["employee_id"], req["target_date"]
        put(
            "requests",
            (emp, day),
            f"勤務希望 {show(emp)} {day}",
            req["request_type"],
            req["shift_type_id"],
            req["source"],
        )
    for rule, name, day, count, members in data["staffing_groups"]:
        put("groups", (rule, day), f"グループ {name} {day}", count, *sorted(members))
    for day, sid, floors in data.get("group_floors", ()):
        put("group_floors", (day, sid), f"自動配置の所属 {day} {show(sid)}", *floors)
    group_names = {row[0]: row[1] for row in data["staffing_groups"]}
    for day, kind, target, count in data.get("staffing_exceptions", ()):
        label = show(target) if kind == "shift" else group_names.get(target, "対象外グループ")
        put("staffing_exceptions", (day, kind, target), f"日付別例外 {day} {label}",
            "無効" if count is None else f"{count}名")
    for section, (title, size) in ROWS.items():
        for row in data[section]:
            keys = tuple(row[: size or len(row)])
            label = title + " " + " ".join(map(show, keys))
            put(section, keys, label, *(row[size:] if size else ["あり"]))
    put("previous", (), "前期間確定版", data["has_previous_final_version"])
    return {"rows": rows, "options": {key: data[key] for key in OPTIONS}}


def compare_conditions(saved: dict | None, current: dict | None) -> list[dict[str, str]] | None:
    if saved is None or current is None:
        return None
    old, new = saved["rows"], current["rows"]
    changes = []
    for key in sorted(old.keys() | new.keys()):
        label = (new.get(key) or old[key])[0]
        before = old[key][1] if key in old else "登録なし"
        after = new[key][1] if key in new else "登録なし"
        if before != after:
            changes.append({"label": label, "before": before, "after": after})
    return changes
