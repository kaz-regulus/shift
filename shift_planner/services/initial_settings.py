from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, BinaryIO

from flask import current_app
from openpyxl import Workbook, load_workbook
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, selectinload

from shift_planner.db import get_session
from shift_planner.domain import EmploymentType, Floor, RequestType, RuleScope, ShiftCategory
from shift_planner.models import (
    Assignment,
    Employee,
    EmployeePartNthWeekdayDefault,
    EmployeePartWeeklyDefault,
    EmployeeShiftBan,
    EmployeeShiftCategoryBan,
    EmployeeShiftCategorySequenceBan,
    EmployeeShiftCapability,
    EmployeeShiftSequenceBan,
    EmployeeWeekdayShiftCategoryBan,
    EmployeeWeekdayShiftBan,
    ExternalNightLeader,
    PartTimePattern,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ScheduleVersion,
    ScheduleWarning,
    ShiftRequest,
    ShiftType,
    StaffingGroupRule,
    StaffingGroupRuleMember,
    StaffingRule,
)
from shift_planner.services.backup import create_backup_zip
from shift_planner.services.employees import employee_code_for_index
from shift_planner.services.seed import ensure_system_shift_types
from shift_planner.services.staffing_groups import ensure_default_staffing_group_rules

REQUIRED_SHEETS = {
    "職員マスタ",
    "勤務禁止",
    "曜日ルール",
    "組合せルール",
    "勤務種属性",
}

WEEKDAY_COLUMNS = [
    "part_default_mon",
    "part_default_tue",
    "part_default_wed",
    "part_default_thu",
    "part_default_fri",
    "part_default_sat",
    "part_default_sun",
]


@dataclass(slots=True)
class ParsedInitialSettings:
    employees: list[dict[str, Any]]
    shifts: list[dict[str, Any]]
    shift_bans: list[tuple[str, str]]
    weekday_bans: list[tuple[str, int, int, str]]
    sequence_bans: list[tuple[str, str, str]]
    part_defaults: list[tuple[str, int, RequestType | None, str | None]]
    shift_category_bans: list[tuple[str, ShiftCategory]] = field(default_factory=list)
    weekday_category_bans: list[tuple[str, int, int, ShiftCategory]] = field(default_factory=list)
    category_sequence_bans: list["ParsedCategorySequenceBan"] = field(default_factory=list)
    part_nth_defaults: list[tuple[str, int, int, RequestType | None, str | None]] = field(
        default_factory=list
    )
    staffing_group_rules: list["ParsedStaffingGroupRule"] = field(default_factory=list)


@dataclass(slots=True)
class ParsedCategorySequenceBan:
    employee_id: str
    preceding_shift_type_id: str | None
    preceding_category: ShiftCategory | None
    following_shift_type_id: str | None
    following_category: ShiftCategory | None


@dataclass(slots=True)
class ParsedStaffingGroupRule:
    id: str | None
    name: str
    scope: RuleScope
    weekday: int | None
    target_date: date | None
    min_count: int
    active: bool
    member_shift_type_ids: list[str]


def initial_settings_path() -> Path | None:
    config = current_app.config["APP_CONFIG"]
    if config.initial_settings_path and config.initial_settings_path.exists():
        return config.initial_settings_path
    return None


def initial_settings_status() -> dict[str, Any]:
    path = initial_settings_path()
    if not path:
        return {"available": False, "exists": False, "valid": False, "path": None}
    parsed = parse_initial_settings(path)
    return {
        "available": True,
        "exists": True,
        "valid": True,
        "path": str(path),
        "employees": len(parsed.employees),
        "shifts": len(parsed.shifts),
        "shift_types": len(parsed.shifts),
        "shift_bans": len(parsed.shift_bans),
        "shift_category_bans": len(parsed.shift_category_bans),
        "weekday_bans": len(parsed.weekday_bans),
        "weekday_category_bans": len(parsed.weekday_category_bans),
        "sequence_bans": len(parsed.sequence_bans),
        "category_sequence_bans": len(parsed.category_sequence_bans),
        "part_defaults": len(parsed.part_defaults),
        "part_nth_defaults": len(parsed.part_nth_defaults),
        "staffing_group_rules": len(parsed.staffing_group_rules),
    }


def _records(workbook: Any, sheet_name: str) -> list[dict[str, Any]]:
    sheet = workbook[sheet_name]
    rows = list(sheet.iter_rows(values_only=True))
    if not rows:
        return []
    headers = [str(value).strip() if value is not None else "" for value in rows[0]]
    result: list[dict[str, Any]] = []
    for row in rows[1:]:
        if not any(value not in {None, ""} for value in row):
            continue
        result.append(
            {
                header: row[index] if index < len(row) else None
                for index, header in enumerate(headers)
                if header
            }
        )
    return result


def _optional_records(workbook: Any, sheet_name: str) -> list[dict[str, Any]]:
    if sheet_name not in workbook.sheetnames:
        return []
    return _records(workbook, sheet_name)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _bool(value: Any) -> bool:
    if value in {None, ""}:
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on", "有", "可"}


def _int(value: Any, default: int = 0) -> int:
    if value in {None, ""}:
        return default
    return int(value)


def _enum_value(enum_class: type[Any], value: Any, label: str) -> Any:
    text = _text(value)
    try:
        return enum_class(text)
    except ValueError as exc:
        raise ValueError(f"{label}が不正です: {text}") from exc


def _optional_category(value: Any, *, allow_absence: bool = False) -> ShiftCategory | None:
    text = _text(value)
    if not text:
        return None
    category = _enum_value(ShiftCategory, text, "勤務分類")
    if category == ShiftCategory.ABSENCE and not allow_absence:
        raise ValueError("欠勤分類は初期設定の禁止設定に使用できません")
    return category


def _optional_date(value: Any) -> date | None:
    if value in {None, ""}:
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def _floor(value: Any) -> Floor:
    mapping = {
        "3階": Floor.FLOOR_3,
        "4階": Floor.FLOOR_4,
        "共通": Floor.COMMON,
        "指定なし": Floor.NONE,
        "3F": Floor.FLOOR_3,
        "4F": Floor.FLOOR_4,
        "COMMON": Floor.COMMON,
        "NONE": Floor.NONE,
    }
    return mapping.get(str(value).strip(), Floor.NONE)


def _employment(value: Any) -> EmploymentType:
    return (
        EmploymentType.PART_TIME
        if str(value).strip() in {"パート", "PART_TIME"}
        else EmploymentType.FULL_TIME
    )


def _shift_floor(code: str, display: str) -> Floor:
    if code == "SHIFT_18":
        return Floor.FLOOR_3
    if code.startswith("SHIFT_3_") or display.startswith("3"):
        return Floor.FLOOR_3
    if code.startswith("SHIFT_4_") or display.startswith("4"):
        return Floor.FLOOR_4
    if code in {"SHIFT_REST", "SHIFT_PAID_LEAVE"}:
        return Floor.NONE
    return Floor.COMMON


def _shift_category(code: str, row: dict[str, Any]) -> ShiftCategory:
    category_value = _text(row.get("category"))
    if category_value:
        return _enum_value(ShiftCategory, category_value, "勤務分類")
    display = str(row.get("display_name") or "")
    if code == "SHIFT_REST":
        return ShiftCategory.REST
    if code == "SHIFT_PAID_LEAVE":
        return ShiftCategory.PAID_LEAVE
    if code == "SHIFT_POST_NIGHT":
        return ShiftCategory.POST_NIGHT
    if code == "SHIFT_TRAINING":
        return ShiftCategory.TRAINING
    if code == "SHIFT_TRIP":
        return ShiftCategory.TRAVEL
    if code == "SHIFT_18":
        return ShiftCategory.LATE
    if "NIGHT" in code:
        return ShiftCategory.NIGHT
    if "LATE" in code or display.endswith("遅") or display.startswith("遅"):
        return ShiftCategory.LATE
    if "EARLY" in code or code == "SHIFT_F" or _bool(row.get("early_contrib")):
        return ShiftCategory.EARLY
    if "TRIANGLE" in code or "PART" in code:
        return ShiftCategory.DAY
    return ShiftCategory.OTHER


def _color_class(category: ShiftCategory) -> str:
    return {
        ShiftCategory.EARLY: "shift-early",
        ShiftCategory.DAY: "shift-day",
        ShiftCategory.LATE: "shift-late",
        ShiftCategory.NIGHT: "shift-night",
        ShiftCategory.POST_NIGHT: "shift-post-night",
        ShiftCategory.REST: "shift-rest",
        ShiftCategory.PAID_LEAVE: "shift-leave",
    }.get(category, "shift-other")


def _shift_row(row: dict[str, Any]) -> dict[str, Any]:
    code = str(row["code"]).strip()
    display = str(row.get("display_name") or row.get("name") or code).strip()
    symbol = str(row.get("symbol") or display).strip()
    category = _shift_category(code, row)
    holiday_units = _int(row.get("holiday_units"), 0)
    paid_leave_units = _int(row.get("paid_leave_units"), 0)
    if "holiday_units" not in row and code == "SHIFT_REST":
        holiday_units = 2
    elif "paid_leave_units" not in row and code == "SHIFT_PAID_LEAVE":
        paid_leave_units = 2
    elif "holiday_units" not in row and (
        code == "SHIFT_EARLY_REST" or code == "SHIFT_REST_EARLY"
    ):
        holiday_units = 1
    elif "paid_leave_units" not in row and code == "SHIFT_EARLY_PAID_LEAVE":
        paid_leave_units = 1
    counts_toward_staffing = (
        not _bool(row.get("is_rest_like"))
        and category
        not in {
            ShiftCategory.POST_NIGHT,
            ShiftCategory.REST,
            ShiftCategory.PAID_LEAVE,
            ShiftCategory.TRAINING,
            ShiftCategory.TRAVEL,
        }
        and not code.startswith("SHIFT_PART_")
    )
    return {
        "code": code,
        "name": display,
        "symbol": symbol,
        "floor": _floor(row.get("floor")) if _text(row.get("floor")) else _shift_floor(code, display),
        "category": category,
        "active": _bool(row.get("active")) if "active" in row else code != "SHIFT_3_LATE",
        "display_order": _int(row.get("sort_order")),
        "holiday_units": holiday_units,
        "paid_leave_units": paid_leave_units,
        "counts_as_work_day": (
            _bool(row.get("counts_as_work_day"))
            if "counts_as_work_day" in row
            else _bool(row.get("work_day"))
        ),
        "counts_toward_staffing": (
            _bool(row.get("counts_toward_staffing"))
            if "counts_toward_staffing" in row
            else counts_toward_staffing
        ),
        "requires_one_staffing": (
            _bool(row.get("requires_one_staffing"))
            if "requires_one_staffing" in row
            else code == "SHIFT_18"
            or (code != "SHIFT_3_LATE" and _bool(row.get("is_daily_required")))
        ),
        "allow_without_staffing_rule": (
            _bool(row.get("allow_without_staffing_rule"))
            if "allow_without_staffing_rule" in row
            else code == "SHIFT_EARLY_COMMON"
        ),
        "request_only": (
            _bool(row.get("request_only"))
            if "request_only" in row
            else category in {ShiftCategory.TRAINING, ShiftCategory.TRAVEL}
            or code in {"SHIFT_PART_3", "SHIFT_PART_4"}
        ),
        "part_time_only": (
            _bool(row.get("part_time_only"))
            if "part_time_only" in row
            else code in {"SHIFT_PART_3", "SHIFT_PART_4"}
        ),
        "is_night_leader": (
            _bool(row.get("is_night_leader"))
            if "is_night_leader" in row
            else code == "SHIFT_NIGHT_LEADER"
        ),
        "color_class": _text(row.get("color_class")) or _color_class(category),
        "staffing_credit_shift_code": _text(row.get("staffing_credit_shift_code")),
        "successor_day1_code": _text(row.get("successor_day1_code")),
        "successor_day2_code": _text(row.get("successor_day2_code")),
    }


def _part_default(
    value: Any, shifts_by_symbol: dict[str, str]
) -> tuple[RequestType | None, str | None]:
    text = str(value or "").strip()
    if not text:
        return None, None
    if text in {"休", "公休"}:
        return RequestType.OFF, None
    if text in {"有", "有休"}:
        return RequestType.PAID_LEAVE, None
    shift_id = shifts_by_symbol.get(text)
    if not shift_id:
        raise ValueError(f"曜日既定の勤務記号が不明です: {text}")
    return RequestType.SHIFT, shift_id


def _shift_code_value(
    row: dict[str, Any], key: str, shift_ids_by_code: dict[str, str], label: str
) -> str | None:
    code = _text(row.get(key))
    if not code:
        return None
    if code not in shift_ids_by_code:
        raise ValueError(f"{label}に不明な勤務があります: {code}")
    return shift_ids_by_code[code]


def _target_pair(
    row: dict[str, Any],
    *,
    shift_key: str,
    category_key: str,
    shift_ids_by_code: dict[str, str],
    label: str,
) -> tuple[str | None, ShiftCategory | None]:
    shift_id = _shift_code_value(row, shift_key, shift_ids_by_code, label)
    category = _optional_category(row.get(category_key))
    if bool(shift_id) == bool(category):
        raise ValueError(f"{label}は勤務または分類のどちらか一方だけを指定してください")
    return shift_id, category


def _request_value(
    request_type_value: Any, shift_code_value: Any, shift_ids_by_code: dict[str, str]
) -> tuple[RequestType | None, str | None]:
    shift_id = _shift_code_value(
        {"shift_code": shift_code_value}, "shift_code", shift_ids_by_code, "曜日既定"
    )
    request_type_text = _text(request_type_value)
    if shift_id:
        return RequestType.SHIFT, shift_id
    if not request_type_text:
        return None, None
    return _enum_value(RequestType, request_type_text, "曜日既定の種類"), None


def parse_initial_settings(source: Path | BinaryIO) -> ParsedInitialSettings:
    workbook = load_workbook(source, data_only=True)
    missing = sorted(REQUIRED_SHEETS - set(workbook.sheetnames))
    if missing:
        raise ValueError(f"初期設定Excelのシートが不足しています: {', '.join(missing)}")

    employee_rows = _records(workbook, "職員マスタ")
    shift_rows = _records(workbook, "勤務種属性")
    if not employee_rows:
        raise ValueError("職員マスタが空です")
    if not shift_rows:
        raise ValueError("勤務種属性が空です")

    shifts = [_shift_row(row) for row in shift_rows]
    shift_codes = [item["code"] for item in shifts]
    if len(shift_codes) != len(set(shift_codes)):
        raise ValueError("勤務コードが重複しています")
    for item in shifts:
        for key in (
            "staffing_credit_shift_code",
            "successor_day1_code",
            "successor_day2_code",
        ):
            linked_code = item.get(key)
            if linked_code and linked_code not in shift_codes:
                raise ValueError(f"勤務種属性に不明な参照勤務があります: {linked_code}")

    shift_ids_by_code = {item["code"]: item["code"] for item in shifts}
    shifts_by_symbol = {item["symbol"]: item["code"] for item in shifts}
    employees: list[dict[str, Any]] = []
    employee_ids: set[str] = set()
    part_defaults: list[tuple[str, int, RequestType | None, str | None]] = []
    for row in employee_rows:
        code = str(row["id"]).strip()
        if code in employee_ids:
            raise ValueError(f"職員IDが重複しています: {code}")
        employee_ids.add(code)
        night_min = _int(row.get("min_night_shifts"))
        night_max = _int(row.get("max_night_shifts"))
        employees.append(
            {
                "id": code,
                "code": code,
                "name": str(row.get("display_name") or code).strip(),
                "employment_type": _employment(row.get("employment_type")),
                "primary_floor": _floor(row.get("floor")),
                "active": _bool(row.get("shift_target")),
                "display_order": (
                    _int(row.get("display_order"))
                    if "display_order" in row
                    else (_int(row.get("sort_order")) + 1) * 10
                ),
                "night_min": night_min,
                "night_target": (night_min + night_max + 1) // 2,
                "night_max": night_max,
                "can_work_night": _bool(row.get("can_night")),
                "can_be_night_leader": _bool(row.get("can_ya")),
                "can_after_night_work": _bool(row.get("can_night_to_early_exception")),
                "can_extra_early": _bool(row.get("can_extra_early")),
                "extra_early_max": _int(row.get("extra_early_max"), 1),
                "can_auto_half_day": (
                    True if "can_auto_half_day" not in row else _bool(row.get("can_auto_half_day"))
                ),
                "ignore_holiday_target": _bool(row.get("ignore_holiday_target")),
                "can_cross_floor_support": _bool(row.get("can_cross_floor_support")),
                "default_holiday_target_units": _int(
                    row.get("default_holiday_target_units"), 0
                ),
                "default_paid_leave_target_units": _int(
                    row.get("default_paid_leave_target_units"), 0
                ),
            }
        )
        for weekday, column in enumerate(WEEKDAY_COLUMNS):
            request_type, shift_id = _part_default(row.get(column), shifts_by_symbol)
            if request_type is not None:
                part_defaults.append((code, weekday, request_type, shift_id))

    shift_bans: list[tuple[str, str]] = []
    shift_category_bans: list[tuple[str, ShiftCategory]] = []
    for row in _records(workbook, "勤務禁止"):
        employee_id = str(row["employee_id"]).strip()
        shift_id = _shift_code_value(row, "shift_code", shift_ids_by_code, "勤務禁止")
        category = _optional_category(row.get("category"))
        if shift_id and category:
            raise ValueError("勤務禁止は勤務または分類のどちらか一方だけを指定してください")
        if shift_id:
            shift_bans.append((employee_id, shift_id))
        elif category:
            shift_category_bans.append((employee_id, category))
        else:
            raise ValueError("勤務禁止に勤務または分類が指定されていません")

    weekday_bans: list[tuple[str, int, int, str]] = []
    weekday_category_bans: list[tuple[str, int, int, ShiftCategory]] = []
    for row in _records(workbook, "曜日ルール"):
        employee_id = str(row["employee_id"]).strip()
        nth = _int(row.get("nth"))
        weekday = _int(row.get("weekday"))
        shift_id = _shift_code_value(row, "shift_code", shift_ids_by_code, "曜日ルール")
        category = _optional_category(row.get("category"))
        if shift_id and category:
            raise ValueError("曜日ルールは勤務または分類のどちらか一方だけを指定してください")
        if shift_id:
            weekday_bans.append((employee_id, nth, weekday, shift_id))
        elif category:
            weekday_category_bans.append((employee_id, nth, weekday, category))
        else:
            raise ValueError("曜日ルールに勤務または分類が指定されていません")

    sequence_bans: list[tuple[str, str, str]] = []
    category_sequence_bans: list[ParsedCategorySequenceBan] = []
    for row in _records(workbook, "組合せルール"):
        employee_id = str(row["employee_id"]).strip()
        preceding_shift = _shift_code_value(
            row, "preceding_code", shift_ids_by_code, "組合せルール"
        )
        following_shift = _shift_code_value(
            row, "following_code", shift_ids_by_code, "組合せルール"
        )
        preceding_category = _optional_category(row.get("preceding_category"))
        following_category = _optional_category(row.get("following_category"))
        if preceding_shift and preceding_category:
            raise ValueError("組合せルールの前勤務は勤務または分類のどちらか一方だけです")
        if following_shift and following_category:
            raise ValueError("組合せルールの後勤務は勤務または分類のどちらか一方だけです")
        if not (preceding_shift or preceding_category) or not (
            following_shift or following_category
        ):
            raise ValueError("組合せルールには前勤務と後勤務が必要です")
        if preceding_shift and following_shift:
            sequence_bans.append((employee_id, preceding_shift, following_shift))
        else:
            category_sequence_bans.append(
                ParsedCategorySequenceBan(
                    employee_id=employee_id,
                    preceding_shift_type_id=preceding_shift,
                    preceding_category=preceding_category,
                    following_shift_type_id=following_shift,
                    following_category=following_category,
                )
            )

    part_nth_defaults: list[tuple[str, int, int, RequestType | None, str | None]] = []
    for row in _optional_records(workbook, "曜日既定"):
        employee_id = str(row["employee_id"]).strip()
        nth = _int(row.get("nth"))
        weekday = _int(row.get("weekday"))
        request_type, shift_id = _request_value(
            row.get("request_type"), row.get("shift_code"), shift_ids_by_code
        )
        if nth:
            part_nth_defaults.append((employee_id, nth, weekday, request_type, shift_id))
        else:
            part_defaults.append((employee_id, weekday, request_type, shift_id))

    staffing_group_rules: list[ParsedStaffingGroupRule] = []
    for row in _optional_records(workbook, "勤務グループ人数"):
        member_codes = [
            code.strip()
            for code in str(row.get("member_shift_codes") or "").split(",")
            if code.strip()
        ]
        member_ids = [
            shift_ids_by_code[code]
            for code in member_codes
            if code in shift_ids_by_code
        ]
        if len(member_ids) != len(member_codes):
            raise ValueError("勤務グループ人数に不明な勤務があります")
        if not member_ids:
            raise ValueError("勤務グループ人数の対象勤務が空です")
        scope = _enum_value(RuleScope, row.get("scope") or RuleScope.WEEKDAY.value, "優先度")
        staffing_group_rules.append(
            ParsedStaffingGroupRule(
                id=_text(row.get("id")) or None,
                name=_text(row.get("name")),
                scope=scope,
                weekday=_int(row.get("weekday")) if scope == RuleScope.WEEKDAY else None,
                target_date=_optional_date(row.get("target_date")) if scope == RuleScope.DATE else None,
                min_count=_int(row.get("min_count")),
                active=_bool(row.get("active")) if "active" in row else True,
                member_shift_type_ids=member_ids,
            )
        )

    for employee_id, shift_id in shift_bans:
        if employee_id not in employee_ids or shift_id not in shift_ids_by_code.values():
            raise ValueError("勤務禁止に不明な職員または勤務があります")
    for employee_id, _category in shift_category_bans:
        if employee_id not in employee_ids:
            raise ValueError("勤務禁止に不明な職員があります")
    for employee_id, _nth, weekday, shift_id in weekday_bans:
        if employee_id not in employee_ids or shift_id not in shift_ids_by_code.values():
            raise ValueError("曜日ルールに不明な職員または勤務があります")
        if weekday < 0 or weekday > 6:
            raise ValueError("曜日ルールのweekdayが範囲外です")
    for employee_id, nth, weekday, _category in weekday_category_bans:
        if employee_id not in employee_ids:
            raise ValueError("曜日ルールに不明な職員があります")
        if nth < 0 or nth > 5 or weekday < 0 or weekday > 6:
            raise ValueError("曜日ルールの第n曜日指定が範囲外です")
    for employee_id, preceding, following in sequence_bans:
        if (
            employee_id not in employee_ids
            or preceding not in shift_ids_by_code.values()
            or following not in shift_ids_by_code.values()
        ):
            raise ValueError("組合せルールに不明な職員または勤務があります")
    for item in category_sequence_bans:
        if item.employee_id not in employee_ids:
            raise ValueError("組合せルールに不明な職員があります")
        if item.preceding_shift_type_id and item.preceding_shift_type_id not in shift_ids_by_code.values():
            raise ValueError("組合せルールに不明な前勤務があります")
        if item.following_shift_type_id and item.following_shift_type_id not in shift_ids_by_code.values():
            raise ValueError("組合せルールに不明な後勤務があります")
    for employee_id, nth, weekday, _request_type, shift_id in part_nth_defaults:
        if employee_id not in employee_ids or (shift_id and shift_id not in shift_ids_by_code.values()):
            raise ValueError("曜日既定に不明な職員または勤務があります")
        if nth < 1 or nth > 5 or weekday < 0 or weekday > 6:
            raise ValueError("曜日既定の第n曜日指定が範囲外です")
    for rule in staffing_group_rules:
        if rule.scope == RuleScope.WEEKDAY and (rule.weekday is None or rule.weekday < 0 or rule.weekday > 6):
            raise ValueError("勤務グループ人数の曜日が範囲外です")
        if rule.scope == RuleScope.DATE and rule.target_date is None:
            raise ValueError("勤務グループ人数の特定日が未入力です")
        if rule.min_count < 0:
            raise ValueError("勤務グループ人数の下限人数が不正です")

    return ParsedInitialSettings(
        employees=employees,
        shifts=shifts,
        shift_bans=shift_bans,
        weekday_bans=weekday_bans,
        sequence_bans=sequence_bans,
        part_defaults=part_defaults,
        shift_category_bans=shift_category_bans,
        weekday_category_bans=weekday_category_bans,
        category_sequence_bans=category_sequence_bans,
        part_nth_defaults=part_nth_defaults,
        staffing_group_rules=staffing_group_rules,
    )


def apply_initial_settings(
    session: Session, parsed: ParsedInitialSettings, *, backup_reason: str
) -> Path:
    backup_path = create_backup_zip(reason=backup_reason, copy_external=False)

    session.execute(delete(Assignment))
    session.execute(delete(ScheduleWarning))
    session.execute(delete(ScheduleVersion))
    session.execute(delete(ShiftRequest))
    session.execute(delete(PeriodEmployeeSetting))
    session.execute(delete(ExternalNightLeader))
    session.execute(delete(SchedulePeriod))
    session.execute(delete(StaffingGroupRuleMember))
    session.execute(delete(StaffingGroupRule))
    session.execute(delete(StaffingRule))
    session.execute(delete(PartTimePattern))
    session.execute(delete(EmployeePartNthWeekdayDefault))
    session.execute(delete(EmployeePartWeeklyDefault))
    session.execute(delete(EmployeeWeekdayShiftCategoryBan))
    session.execute(delete(EmployeeWeekdayShiftBan))
    session.execute(delete(EmployeeShiftCategorySequenceBan))
    session.execute(delete(EmployeeShiftSequenceBan))
    session.execute(delete(EmployeeShiftCategoryBan))
    session.execute(delete(EmployeeShiftBan))
    session.execute(delete(EmployeeShiftCapability))
    session.execute(delete(Employee))
    session.execute(
        update(ShiftType).values(
            staffing_credit_shift_id=None,
            successor_day1_id=None,
            successor_day2_id=None,
        )
    )
    session.execute(delete(ShiftType))
    session.flush()

    shifts_by_code: dict[str, ShiftType] = {}
    for row in parsed.shifts:
        shift_data = dict(row)
        shift_data.pop("staffing_credit_shift_code", None)
        shift_data.pop("successor_day1_code", None)
        shift_data.pop("successor_day2_code", None)
        shift = ShiftType(id=shift_data["code"], **shift_data)
        session.add(shift)
        shifts_by_code[shift.code] = shift
    session.flush()
    rest = shifts_by_code.get("SHIFT_REST")
    post_night = shifts_by_code.get("SHIFT_POST_NIGHT")
    leader_night = shifts_by_code.get("SHIFT_NIGHT_LEADER")
    leader_post_night = shifts_by_code.get("SHIFT_LEADER_POST_NIGHT")
    if leader_night and not leader_post_night:
        leader_post_night = ShiftType(
            id="SHIFT_LEADER_POST_NIGHT",
            code="SHIFT_LEADER_POST_NIGHT",
            name="夜勤リーダー明け",
            symbol="ア",
            floor=Floor.NONE,
            category=ShiftCategory.POST_NIGHT,
            active=True,
            display_order=leader_night.display_order + 1,
            holiday_units=0,
            paid_leave_units=0,
            counts_as_work_day=True,
            counts_toward_staffing=False,
            requires_one_staffing=False,
            allow_without_staffing_rule=False,
            request_only=False,
            part_time_only=False,
            is_night_leader=False,
            color_class="shift-post-night",
        )
        session.add(leader_post_night)
        shifts_by_code[leader_post_night.code] = leader_post_night
        session.flush()
    early_common = shifts_by_code.get("SHIFT_EARLY_COMMON")
    for shift in shifts_by_code.values():
        if shift.category == ShiftCategory.NIGHT:
            shift.successor_day1_id = (
                leader_post_night.id
                if shift.code == "SHIFT_NIGHT_LEADER" and leader_post_night
                else post_night.id if post_night else None
            )
            shift.successor_day2_id = rest.id if rest else None
        if shift.code in {
            "SHIFT_EARLY_REST",
            "SHIFT_REST_EARLY",
            "SHIFT_EARLY_PAID_LEAVE",
        } and early_common:
            shift.staffing_credit_shift_id = early_common.id
    for row in parsed.shifts:
        shift = shifts_by_code[row["code"]]
        staffing_credit_code = row.get("staffing_credit_shift_code")
        successor_day1_code = row.get("successor_day1_code")
        successor_day2_code = row.get("successor_day2_code")
        if staffing_credit_code:
            shift.staffing_credit_shift_id = shifts_by_code[staffing_credit_code].id
        if successor_day1_code:
            shift.successor_day1_id = shifts_by_code[successor_day1_code].id
        if successor_day2_code:
            shift.successor_day2_id = shifts_by_code[successor_day2_code].id

    for index, row in enumerate(
        sorted(parsed.employees, key=lambda item: (item["display_order"], item["name"], item["id"])),
        start=1,
    ):
        employee_data = dict(row)
        employee_data["code"] = employee_code_for_index(index)
        employee_data["extra_early_max"] = max(1, int(employee_data.get("extra_early_max") or 0))
        session.add(Employee(**employee_data))
    session.flush()
    for employee_id, shift_id in parsed.shift_bans:
        session.add(EmployeeShiftBan(employee_id=employee_id, shift_type_id=shift_id))
    for employee_id, category in parsed.shift_category_bans:
        session.add(EmployeeShiftCategoryBan(employee_id=employee_id, category=category))
    for employee_id, nth, weekday, shift_id in parsed.weekday_bans:
        session.add(
            EmployeeWeekdayShiftBan(
                employee_id=employee_id,
                nth=nth,
                weekday=weekday,
                shift_type_id=shift_id,
            )
        )
    for employee_id, nth, weekday, category in parsed.weekday_category_bans:
        session.add(
            EmployeeWeekdayShiftCategoryBan(
                employee_id=employee_id,
                nth=nth,
                weekday=weekday,
                category=category,
            )
        )
    for employee_id, preceding, following in parsed.sequence_bans:
        session.add(
            EmployeeShiftSequenceBan(
                employee_id=employee_id,
                preceding_shift_type_id=preceding,
                following_shift_type_id=following,
            )
        )
    for item in parsed.category_sequence_bans:
        session.add(
            EmployeeShiftCategorySequenceBan(
                employee_id=item.employee_id,
                preceding_shift_type_id=item.preceding_shift_type_id,
                preceding_category=item.preceding_category,
                following_shift_type_id=item.following_shift_type_id,
                following_category=item.following_category,
            )
        )
    for employee_id, weekday, request_type, shift_id in parsed.part_defaults:
        session.add(
            EmployeePartWeeklyDefault(
                employee_id=employee_id,
                weekday=weekday,
                request_type=request_type,
                shift_type_id=shift_id,
            )
        )
    for employee_id, nth, weekday, request_type, shift_id in parsed.part_nth_defaults:
        session.add(
            EmployeePartNthWeekdayDefault(
                employee_id=employee_id,
                nth=nth,
                weekday=weekday,
                request_type=request_type,
                shift_type_id=shift_id,
            )
        )
    for item in parsed.staffing_group_rules:
        rule_data = dict(
            name=item.name,
            scope=item.scope,
            weekday=item.weekday,
            target_date=item.target_date,
            min_count=item.min_count,
            active=item.active,
        )
        if item.id:
            rule_data["id"] = item.id
        rule = StaffingGroupRule(
            **rule_data,
        )
        rule.members = [
            StaffingGroupRuleMember(shift_type_id=shift_id)
            for shift_id in item.member_shift_type_ids
        ]
        session.add(rule)
    ensure_system_shift_types(session)
    if not parsed.staffing_group_rules:
        ensure_default_staffing_group_rules(session)
    session.commit()
    return backup_path


def _append_sheet(
    workbook: Workbook, title: str, headers: list[str], rows: list[list[Any]]
) -> None:
    sheet = workbook.create_sheet(title)
    sheet.append(headers)
    for row in rows:
        sheet.append(row)


def export_current_initial_settings(session: Session, target_path: Path) -> Path:
    workbook = Workbook()
    workbook.remove(workbook.active)

    employees = session.scalars(
        select(Employee).order_by(Employee.display_order, Employee.name, Employee.id)
    ).all()
    shifts = session.scalars(
        select(ShiftType).order_by(ShiftType.display_order, ShiftType.symbol, ShiftType.code)
    ).all()
    shifts_by_id = {shift.id: shift for shift in shifts}

    _append_sheet(
        workbook,
        "職員マスタ",
        [
            "id",
            "display_name",
            "employment_type",
            "floor",
            "shift_target",
            "display_order",
            "min_night_shifts",
            "max_night_shifts",
            "can_night",
            "can_ya",
            "can_night_to_early_exception",
            "can_extra_early",
            "extra_early_max",
            "can_auto_half_day",
            "ignore_holiday_target",
            "can_cross_floor_support",
            "default_holiday_target_units",
            "default_paid_leave_target_units",
        ],
        [
            [
                employee.id,
                employee.name,
                employee.employment_type.value,
                employee.primary_floor.value,
                employee.active,
                employee.display_order,
                employee.night_min,
                employee.night_max,
                employee.can_work_night,
                employee.can_be_night_leader,
                employee.can_after_night_work,
                employee.can_extra_early,
                employee.extra_early_max,
                employee.can_auto_half_day,
                employee.ignore_holiday_target,
                employee.can_cross_floor_support,
                employee.default_holiday_target_units,
                employee.default_paid_leave_target_units,
            ]
            for employee in employees
        ],
    )

    _append_sheet(
        workbook,
        "勤務種属性",
        [
            "code",
            "name",
            "symbol",
            "floor",
            "category",
            "active",
            "sort_order",
            "holiday_units",
            "paid_leave_units",
            "counts_as_work_day",
            "counts_toward_staffing",
            "requires_one_staffing",
            "allow_without_staffing_rule",
            "request_only",
            "part_time_only",
            "is_night_leader",
            "color_class",
            "staffing_credit_shift_code",
            "successor_day1_code",
            "successor_day2_code",
        ],
        [
            [
                shift.code,
                shift.name,
                shift.symbol,
                shift.floor.value,
                shift.category.value,
                shift.active,
                shift.display_order,
                shift.holiday_units,
                shift.paid_leave_units,
                shift.counts_as_work_day,
                shift.counts_toward_staffing,
                shift.requires_one_staffing,
                shift.allow_without_staffing_rule,
                shift.request_only,
                shift.part_time_only,
                shift.is_night_leader,
                shift.color_class,
                shifts_by_id[shift.staffing_credit_shift_id].code
                if shift.staffing_credit_shift_id in shifts_by_id
                else "",
                shifts_by_id[shift.successor_day1_id].code
                if shift.successor_day1_id in shifts_by_id
                else "",
                shifts_by_id[shift.successor_day2_id].code
                if shift.successor_day2_id in shifts_by_id
                else "",
            ]
            for shift in shifts
        ],
    )

    _append_sheet(
        workbook,
        "勤務禁止",
        ["employee_id", "shift_code", "category"],
        [
            [ban.employee_id, shifts_by_id[ban.shift_type_id].code, ""]
            for ban in session.scalars(
                select(EmployeeShiftBan).order_by(
                    EmployeeShiftBan.employee_id, EmployeeShiftBan.shift_type_id
                )
            ).all()
            if ban.shift_type_id in shifts_by_id
        ]
        + [
            [ban.employee_id, "", ban.category.value]
            for ban in session.scalars(
                select(EmployeeShiftCategoryBan).order_by(
                    EmployeeShiftCategoryBan.employee_id, EmployeeShiftCategoryBan.category
                )
            ).all()
        ],
    )

    _append_sheet(
        workbook,
        "曜日ルール",
        ["employee_id", "nth", "weekday", "shift_code", "category"],
        [
            [ban.employee_id, ban.nth, ban.weekday, shifts_by_id[ban.shift_type_id].code, ""]
            for ban in session.scalars(
                select(EmployeeWeekdayShiftBan).order_by(
                    EmployeeWeekdayShiftBan.employee_id,
                    EmployeeWeekdayShiftBan.nth,
                    EmployeeWeekdayShiftBan.weekday,
                )
            ).all()
            if ban.shift_type_id in shifts_by_id
        ]
        + [
            [ban.employee_id, ban.nth, ban.weekday, "", ban.category.value]
            for ban in session.scalars(
                select(EmployeeWeekdayShiftCategoryBan).order_by(
                    EmployeeWeekdayShiftCategoryBan.employee_id,
                    EmployeeWeekdayShiftCategoryBan.nth,
                    EmployeeWeekdayShiftCategoryBan.weekday,
                )
            ).all()
        ],
    )

    _append_sheet(
        workbook,
        "組合せルール",
        [
            "employee_id",
            "preceding_code",
            "preceding_category",
            "following_code",
            "following_category",
        ],
        [
            [
                ban.employee_id,
                shifts_by_id[ban.preceding_shift_type_id].code,
                "",
                shifts_by_id[ban.following_shift_type_id].code,
                "",
            ]
            for ban in session.scalars(
                select(EmployeeShiftSequenceBan).order_by(EmployeeShiftSequenceBan.employee_id)
            ).all()
            if ban.preceding_shift_type_id in shifts_by_id
            and ban.following_shift_type_id in shifts_by_id
        ]
        + [
            [
                ban.employee_id,
                shifts_by_id[ban.preceding_shift_type_id].code
                if ban.preceding_shift_type_id in shifts_by_id
                else "",
                ban.preceding_category.value if ban.preceding_category else "",
                shifts_by_id[ban.following_shift_type_id].code
                if ban.following_shift_type_id in shifts_by_id
                else "",
                ban.following_category.value if ban.following_category else "",
            ]
            for ban in session.scalars(
                select(EmployeeShiftCategorySequenceBan).order_by(
                    EmployeeShiftCategorySequenceBan.employee_id
                )
            ).all()
        ],
    )

    _append_sheet(
        workbook,
        "曜日既定",
        ["employee_id", "nth", "weekday", "request_type", "shift_code"],
        [
            [
                item.employee_id,
                0,
                item.weekday,
                item.request_type.value if item.request_type else "",
                shifts_by_id[item.shift_type_id].code if item.shift_type_id in shifts_by_id else "",
            ]
            for item in session.scalars(
                select(EmployeePartWeeklyDefault).order_by(
                    EmployeePartWeeklyDefault.employee_id, EmployeePartWeeklyDefault.weekday
                )
            ).all()
        ]
        + [
            [
                item.employee_id,
                item.nth,
                item.weekday,
                item.request_type.value if item.request_type else "",
                shifts_by_id[item.shift_type_id].code if item.shift_type_id in shifts_by_id else "",
            ]
            for item in session.scalars(
                select(EmployeePartNthWeekdayDefault).order_by(
                    EmployeePartNthWeekdayDefault.employee_id,
                    EmployeePartNthWeekdayDefault.nth,
                    EmployeePartNthWeekdayDefault.weekday,
                )
            ).all()
        ],
    )

    staffing_groups = session.scalars(
        select(StaffingGroupRule)
        .options(selectinload(StaffingGroupRule.members))
        .order_by(StaffingGroupRule.name, StaffingGroupRule.scope, StaffingGroupRule.weekday)
    ).all()
    _append_sheet(
        workbook,
        "勤務グループ人数",
        ["id", "name", "scope", "weekday", "target_date", "min_count", "active", "member_shift_codes"],
        [
            [
                rule.id,
                rule.name,
                rule.scope.value,
                rule.weekday if rule.weekday is not None else "",
                rule.target_date.isoformat() if rule.target_date else "",
                rule.min_count,
                rule.active,
                ",".join(
                    shifts_by_id[member.shift_type_id].code
                    for member in rule.members
                    if member.shift_type_id in shifts_by_id
                ),
            ]
            for rule in staffing_groups
        ],
    )

    target_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(target_path)
    return target_path


def restore_initial_settings() -> dict[str, Any]:
    path = initial_settings_path()
    if not path:
        return {"success": False, "error": "初期設定Excelが見つかりません"}
    parsed = parse_initial_settings(path)
    backup_path = apply_initial_settings(
        get_session(), parsed, backup_reason="before-initial-settings-restore"
    )
    return {
        "success": True,
        "backup_name": backup_path.name,
        "employees": len(parsed.employees),
        "shift_types": len(parsed.shifts),
        "shift_bans": len(parsed.shift_bans),
        "shift_category_bans": len(parsed.shift_category_bans),
        "weekday_bans": len(parsed.weekday_bans),
        "weekday_category_bans": len(parsed.weekday_category_bans),
        "sequence_bans": len(parsed.sequence_bans),
        "category_sequence_bans": len(parsed.category_sequence_bans),
        "part_defaults": len(parsed.part_defaults),
        "part_nth_defaults": len(parsed.part_nth_defaults),
        "staffing_group_rules": len(parsed.staffing_group_rules),
    }
