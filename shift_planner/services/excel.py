from __future__ import annotations

import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any, BinaryIO

from flask import current_app
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from shift_planner.db import get_session
from shift_planner.domain import (
    EmploymentType,
    Floor,
    RequestType,
    ShiftCategory,
)
from shift_planner.models import (
    Employee,
    EmployeePartNthWeekdayDefault,
    EmployeePartWeeklyDefault,
    EmployeeShiftCapability,
    ExternalNightLeader,
    PartTimePattern,
    SchedulePeriod,
    ScheduleVersion,
    ShiftRequest,
    ShiftType,
)
from shift_planner.services.backup import create_backup_zip
from shift_planner.services.employees import sync_night_capabilities
from shift_planner.services.request_day_shifts import is_request_day_shift_allowed
from shift_planner.services.seed import ensure_default_shift_types
from shift_planner.services.shift_helpers import EXTRA_EARLY_SHIFT_SYMBOL, is_extra_early_shift

HEADER_FILL = PatternFill("solid", fgColor="DCE6F1")
WARNING_FILL = PatternFill("solid", fgColor="FDE9D9")
REQUEST_FILL = PatternFill("solid", fgColor="F4CCCC")
EXTERNAL_NIGHT_LEADER_ROW_ID = "__EXTERNAL_NIGHT_LEADER__"
EXTERNAL_NIGHT_LEADER_LABEL = "\u5916\u90e8\u591c\u52e4\u30ea\u30fc\u30c0\u30fc"
REQUEST_WEEKDAY_ROW_LABEL = "曜日"
JAPANESE_WEEKDAYS = ("月", "火", "水", "木", "金", "土", "日")


def _assignment_symbol(row: Any) -> str:
    if row.is_extra_early or is_extra_early_shift(row.shift_type):
        return EXTRA_EARLY_SHIFT_SYMBOL
    return row.symbol_snapshot


def _assignment_holiday_units(row: Any) -> int:
    legacy_extra_units = 2 if row.is_extra_early and not is_extra_early_shift(row.shift_type) else 0
    return row.shift_type.holiday_units + legacy_extra_units


def _output_path(name: str) -> Path:
    config = current_app.config["APP_CONFIG"]
    path = config.sync_work_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _period_month_label(period: SchedulePeriod) -> str:
    return f"{period.start_date.year}年{period.start_date.month:02d}月"


def _period_range_label(period: SchedulePeriod) -> str:
    return f"{period.start_date.isoformat()}～{period.end_date.isoformat()}"


def _period_file_label(period: SchedulePeriod) -> str:
    return (
        f"{period.start_date.year}{period.start_date.month:02d}_"
        f"{period.start_date.isoformat()}_{period.end_date.isoformat()}"
    )


def _style_header(sheet: Any, row: int = 1) -> None:
    for cell in sheet[row]:
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.freeze_panes = f"A{row + 1}"
    sheet.auto_filter.ref = sheet.dimensions


def _autosize(sheet: Any, maximum: int = 24) -> None:
    for column_cells in sheet.columns:
        length = max(len(str(cell.value or "")) for cell in column_cells)
        sheet.column_dimensions[get_column_letter(column_cells[0].column)].width = min(
            maximum, max(10, length + 2)
        )


def _employee_overlaps_period(employee: Employee, period: SchedulePeriod) -> bool:
    if employee.hired_on and employee.hired_on > period.end_date:
        return False
    if employee.retired_on and employee.retired_on < period.start_date:
        return False
    return True


def _employee_available_on_date(employee: Employee, target_date: date) -> bool:
    if employee.hired_on and target_date < employee.hired_on:
        return False
    if employee.retired_on and target_date > employee.retired_on:
        return False
    return True


def _request_value(request_type: RequestType | None, shift_type_id: str | None) -> str:
    if request_type is None:
        return ""
    if request_type == RequestType.SHIFT:
        return f"shift:{shift_type_id}" if shift_type_id else ""
    return f"request:{request_type.value}"


def _nth_weekday_in_month(target_date: date) -> int:
    return ((target_date.day - 1) // 7) + 1


def _part_default_value(
    default: EmployeePartWeeklyDefault | EmployeePartNthWeekdayDefault | None,
) -> str | None:
    if not default:
        return None
    if default.request_type is None:
        return ""
    return _request_value(default.request_type, default.shift_type_id)


def _is_changed_request_cell(
    employee: Employee,
    request_row: ShiftRequest,
    defaults: dict[tuple[str, int], EmployeePartWeeklyDefault],
    nth_defaults: dict[tuple[str, int, int], EmployeePartNthWeekdayDefault],
) -> bool:
    default_value = _part_default_value(
        nth_defaults.get(
            (
                employee.id,
                _nth_weekday_in_month(request_row.target_date),
                request_row.target_date.weekday(),
            )
        )
    )
    if default_value is None:
        default_value = _part_default_value(
            defaults.get((employee.id, request_row.target_date.weekday()))
        )
    if default_value is not None:
        return _request_value(
            request_row.request_type,
            request_row.shift_type_id,
        ) != default_value
    return True


def _style_schedule_sheet(sheet: Any, date_count: int) -> None:
    for row in sheet.iter_rows():
        for cell in row:
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
                wrap_text=False,
            )
    sheet.column_dimensions["A"].width = 14
    for column in range(2, date_count + 2):
        sheet.column_dimensions[get_column_letter(column)].width = 4
    for column in range(date_count + 2, date_count + 6):
        sheet.column_dimensions[get_column_letter(column)].width = 6


def build_master_template() -> Path:
    ensure_default_shift_types()
    session = get_session()
    workbook = Workbook()
    employees_sheet = workbook.active
    employees_sheet.title = "職員"
    employees_sheet.append(
        [
            "内部ID",
            "職員コード",
            "氏名",
            "雇用区分",
            "主所属",
            "シフト対象",
            "入職日",
            "退職日",
            "最大連勤",
            "夜勤最低",
            "夜勤目標",
            "夜勤最大",
            "明け出勤可",
            "バイト早出可",
            "バイト最大",
            "表示順",
            "夜勤可",
            "夜勤リーダー可",
            "半日出勤自動生成可",
        ]
    )
    for employee in session.scalars(
        select(Employee).order_by(Employee.display_order, Employee.code)
    ).all():
        employees_sheet.append(
            [
                employee.id,
                employee.name,
                employee.employment_type.value,
                employee.primary_floor.value,
                employee.active,
                employee.hired_on,
                employee.retired_on,
                employee.max_consecutive_days,
                employee.night_min,
                employee.night_target,
                employee.night_max,
                employee.can_after_night_work,
                employee.can_extra_early,
                employee.extra_early_max,
                employee.display_order,
                employee.can_work_night,
                employee.can_be_night_leader,
                employee.can_auto_half_day,
            ]
        )
    employee_headers = [
        "内部ID",
        "氏名",
        "雇用区分",
        "主所属",
        "シフト対象",
        "入職日",
        "退職日",
        "最大連勤",
        "夜勤最小",
        "夜勤目標",
        "夜勤最大",
        "明け後勤務可",
        "バイト早出可",
        "バイト早出最大",
        "表示順",
        "夜勤可",
        "夜勤リーダー可",
        "半日出勤自動生成可",
    ]
    for column, header in enumerate(employee_headers, start=1):
        employees_sheet.cell(1, column, header)
    if employees_sheet.max_column > len(employee_headers):
        employees_sheet.delete_cols(
            len(employee_headers) + 1,
            employees_sheet.max_column - len(employee_headers),
        )
    _style_header(employees_sheet)
    employees_sheet.column_dimensions["A"].hidden = True

    shifts_sheet = workbook.create_sheet("勤務区分")
    shifts_sheet.append(
        [
            "内部ID",
            "コード",
            "名称",
            "記号",
            "フロア",
            "分類",
            "使用状態",
            "表示順",
            "勤務別集計の人数算入先コード",
            "公休単位(半日=1)",
            "有休単位(半日=1)",
            "連勤算入",
            "人数算入",
            "夜勤リーダー",
            "翌日コード",
            "翌々日コード",
        ]
    )
    shifts = session.scalars(
        select(ShiftType).order_by(ShiftType.display_order, ShiftType.code)
    ).all()
    shifts_by_id = {item.id: item for item in shifts}
    for shift in shifts:
        shifts_sheet.append(
            [
                shift.id,
                shift.code,
                shift.name,
                shift.symbol,
                shift.floor.value,
                shift.category.value,
                shift.active,
                shift.display_order,
                (
                    shifts_by_id[shift.staffing_credit_shift_id].code
                    if shift.staffing_credit_shift_id
                    else ""
                ),
                shift.holiday_units,
                shift.paid_leave_units,
                shift.counts_as_work_day,
                shift.counts_toward_staffing,
                shift.is_night_leader,
                (
                    shifts_by_id[shift.successor_day1_id].code
                    if shift.successor_day1_id
                    else ""
                ),
                (
                    shifts_by_id[shift.successor_day2_id].code
                    if shift.successor_day2_id
                    else ""
                ),
            ]
        )
    _style_header(shifts_sheet)

    capabilities_sheet = workbook.create_sheet("勤務可否")
    capabilities_sheet.append(
        ["職員コード", "勤務コード", "自動配置可", "希望時可", "所属外応援可"]
    )
    capabilities = session.scalars(
        select(EmployeeShiftCapability)
        .options(
            selectinload(EmployeeShiftCapability.employee),
            selectinload(EmployeeShiftCapability.shift_type),
        )
    ).all()
    for capability in capabilities:
        capabilities_sheet.append(
            [
                capability.employee.id,
                capability.employee.name,
                capability.shift_type.code,
                capability.auto_allowed,
                capability.requested_allowed,
                capability.cross_floor_allowed,
            ]
        )
    capability_headers = ["内部職員ID", "職員", "勤務コード", "自動配置可", "希望時可", "所属外応援可"]
    for column, header in enumerate(capability_headers, start=1):
        capabilities_sheet.cell(1, column, header)
    _style_header(capabilities_sheet)
    capabilities_sheet.column_dimensions["A"].hidden = True

    part_sheet = workbook.create_sheet("パート固定")
    part_sheet.append(["職員コード", "曜日(0=月)", "固定勤務コード", "補充勤務コード", "有効"])
    patterns = session.scalars(
        select(PartTimePattern).options(
            selectinload(PartTimePattern.employee),
            selectinload(PartTimePattern.shift_type),
            selectinload(PartTimePattern.replacement_shift_type),
        )
    ).all()
    for pattern in patterns:
        part_sheet.append(
            [
                pattern.employee.id,
                pattern.employee.name,
                pattern.weekday,
                pattern.shift_type.code,
                pattern.replacement_shift_type.code,
                pattern.active,
            ]
        )
    part_headers = ["内部職員ID", "職員", "曜日(0=月)", "固定勤務コード", "補充勤務コード", "有効"]
    for column, header in enumerate(part_headers, start=1):
        part_sheet.cell(1, column, header)
    _style_header(part_sheet)
    part_sheet.column_dimensions["A"].hidden = True

    guide = workbook.create_sheet("入力ガイド")
    guide.append(["項目", "入力値"])
    guide.append(["雇用区分", "FULL_TIME / PART_TIME"])
    guide.append(["主所属", "3F / 4F / COMMON / NONE"])
    guide.append(["勤務分類", "EARLY / DAY / LATE / NIGHT / POST_NIGHT / REST / PAID_LEAVE"])
    guide.append(["人数範囲", "STANDARD / WEEKDAY / DATE"])
    guide.append(["公休・有休単位", "半日=1、1日=2"])
    _style_header(guide)
    for sheet in workbook.worksheets:
        _autosize(sheet)
    path = _output_path("shift-master-template.xlsx")
    workbook.save(path)
    return path


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "有", "可"}


def _as_date(value: Any) -> date | None:
    if value in {None, ""}:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def _row_value(row: tuple[Any, ...], index: int) -> Any:
    return row[index] if index < len(row) else None


def _used_column_count(row: tuple[Any, ...]) -> int:
    for index in range(len(row) - 1, -1, -1):
        if row[index] not in {None, ""}:
            return index + 1
    return 0


def import_master_workbook(stream: BinaryIO) -> dict[str, Any]:
    try:
        workbook = load_workbook(stream, data_only=True)
    except Exception as error:
        return {"success": False, "errors": [f"Excelを開けません: {error}"]}
    required_sheets = {"職員", "勤務区分", "勤務可否", "パート固定"}
    missing = sorted(required_sheets - set(workbook.sheetnames))
    if missing:
        return {"success": False, "errors": [f"不足シート: {', '.join(missing)}"]}

    errors: list[str] = []
    employee_rows: list[dict[str, Any]] = []
    employee_sheet = workbook["職員"]
    employee_headers = [cell.value for cell in next(employee_sheet.iter_rows(min_row=1, max_row=1))]
    has_legacy_code_column = len(employee_headers) > 1 and employee_headers[1] == "職員コード"
    for row_index, row in enumerate(employee_sheet.iter_rows(min_row=2, values_only=True), 2):
        if not any(value not in {None, ""} for value in row):
            continue
        try:
            offset = 1 if has_legacy_code_column else 0
            employee_data = {
                "id": str(row[0]).strip() if row[0] else None,
                "code": (
                    str(row[1]).strip()
                    if has_legacy_code_column and row[1] not in {None, ""}
                    else None
                ),
                "name": str(_row_value(row, 1 + offset)).strip(),
                "employment_type": EmploymentType(str(_row_value(row, 2 + offset)).strip()),
                "primary_floor": Floor(str(_row_value(row, 3 + offset)).strip()),
                "active": _as_bool(_row_value(row, 4 + offset), True),
                "hired_on": _as_date(_row_value(row, 5 + offset)),
                "retired_on": _as_date(_row_value(row, 6 + offset)),
                "max_consecutive_days": (
                    int(_row_value(row, 7 + offset))
                    if _row_value(row, 7 + offset) not in {None, ""}
                    else None
                ),
                "night_min": int(_row_value(row, 8 + offset) or 0),
                "night_target": int(_row_value(row, 9 + offset) or 0),
                "night_max": int(_row_value(row, 10 + offset) or 0),
                "can_after_night_work": _as_bool(_row_value(row, 11 + offset)),
                "can_extra_early": _as_bool(_row_value(row, 12 + offset)),
                "extra_early_max": (
                    int(_row_value(row, 13 + offset))
                    if _row_value(row, 13 + offset) not in {None, ""}
                    else 1
                ),
                "display_order": (
                    int(_row_value(row, 14 + offset))
                    if _row_value(row, 14 + offset) not in {None, ""}
                    else row_index * 10
                ),
                "can_work_night": (
                    _as_bool(_row_value(row, 15 + offset))
                    if _row_value(row, 15 + offset) not in {None, ""}
                    else int(_row_value(row, 10 + offset) or 0) > 0
                ),
                "can_be_night_leader": (
                    _as_bool(_row_value(row, 16 + offset))
                    if _row_value(row, 16 + offset) not in {None, ""}
                    else False
                ),
                "can_auto_half_day": _as_bool(_row_value(row, 17 + offset), True),
            }
            night_counts = (
                employee_data["night_min"],
                employee_data["night_target"],
                employee_data["night_max"],
            )
            if not night_counts[0] <= night_counts[1] <= night_counts[2]:
                raise ValueError("夜勤回数は最低 <= 目標 <= 最大にしてください")
            if employee_data["can_be_night_leader"] and not employee_data["can_work_night"]:
                raise ValueError("夜勤リーダー可には夜勤可が必要です")
            if not employee_data["can_work_night"] and any(value > 0 for value in night_counts):
                raise ValueError("夜勤不可の職員は夜勤回数を0にしてください")
            if employee_data["can_work_night"] and employee_data["night_max"] == 0:
                raise ValueError("夜勤可の職員は夜勤最大を1回以上にしてください")
            employee_rows.append(employee_data)
        except Exception as error:
            errors.append(f"職員シート{row_index}行: {error}")

    shift_rows: list[dict[str, Any]] = []
    for row_index, row in enumerate(workbook["勤務区分"].iter_rows(min_row=2, values_only=True), 2):
        if not any(value not in {None, ""} for value in row):
            continue
        try:
            shift_rows.append(
                {
                    "id": str(row[0]).strip() if row[0] else None,
                    "code": str(row[1]).strip(),
                    "name": str(row[2]).strip(),
                    "symbol": str(row[3]).strip(),
                    "floor": Floor(str(row[4]).strip()),
                    "category": ShiftCategory(str(row[5]).strip()),
                    "active": _as_bool(row[6], True),
                    "display_order": int(row[7] or 0),
                    "staffing_credit_code": str(row[8]).strip() if row[8] else None,
                    "holiday_units": int(row[9] or 0),
                    "paid_leave_units": int(row[10] or 0),
                    "counts_as_work_day": _as_bool(row[11], True),
                    "counts_toward_staffing": _as_bool(row[12], True),
                    "is_night_leader": _as_bool(row[13]),
                    "successor_day1_code": str(row[14]).strip() if row[14] else None,
                    "successor_day2_code": str(row[15]).strip() if row[15] else None,
                }
            )
        except Exception as error:
            errors.append(f"勤務区分シート{row_index}行: {error}")
    generated_code = 0
    existing_codes = {
        item
        for item in get_session().scalars(select(Employee.code)).all()
        if item.startswith("E") and item[1:].isdigit()
    }
    for row in employee_rows:
        if row["code"]:
            continue
        while True:
            generated_code += 1
            candidate = f"E{generated_code:04d}"
            if candidate not in existing_codes:
                row["code"] = candidate
                existing_codes.add(candidate)
                break
    employee_codes = [row["code"] for row in employee_rows]
    shift_codes = [row["code"] for row in shift_rows]
    if len(employee_codes) != len(set(employee_codes)):
        errors.append("職員コードが重複しています")
    if len(shift_codes) != len(set(shift_codes)):
        errors.append("勤務コードが重複しています")
    if errors:
        return {"success": False, "errors": errors}

    session = get_session()
    try:
        create_backup_zip(reason="before-master-import")
        existing_employees = session.scalars(select(Employee)).all()
        employees_by_id = {item.id: item for item in existing_employees}
        employees_by_code = {item.code: item for item in existing_employees}
        used_employee_codes = set(employees_by_code)
        next_employee_number = max(
            (
                int(code[1:])
                for code in used_employee_codes
                if code.startswith("E") and code[1:].isdigit()
            ),
            default=0,
        )

        def next_internal_employee_code() -> str:
            nonlocal next_employee_number
            while True:
                next_employee_number += 1
                candidate = f"E{next_employee_number:04d}"
                if candidate not in used_employee_codes:
                    used_employee_codes.add(candidate)
                    return candidate

        for row in employee_rows:
            employee = (
                employees_by_id.get(row["id"])
                if row["id"]
                else employees_by_code.get(row["code"])
                if row["code"]
                else None
            )
            data = {key: value for key, value in row.items() if key not in {"id", "code"}}
            if employee:
                for key, value in data.items():
                    setattr(employee, key, value)
            else:
                data["code"] = next_internal_employee_code()
                employee = Employee(**data)
                if row["id"]:
                    employee.id = row["id"]
                session.add(employee)
                session.flush()
                employees_by_id[employee.id] = employee
                if row["code"]:
                    employees_by_code[row["code"]] = employee
        shifts_by_code = {
            item.code: item for item in session.scalars(select(ShiftType)).all()
        }
        for row in shift_rows:
            reference_keys = {
                "staffing_credit_code",
                "successor_day1_code",
                "successor_day2_code",
            }
            data = {
                key: value
                for key, value in row.items()
                if key not in reference_keys and key != "id"
            }
            shift = shifts_by_code.get(row["code"])
            if shift:
                for key, value in data.items():
                    setattr(shift, key, value)
            else:
                shift = ShiftType(**data)
                if row["id"]:
                    shift.id = row["id"]
                session.add(shift)
                shifts_by_code[row["code"]] = shift
        session.flush()
        for row in shift_rows:
            shift = shifts_by_code[row["code"]]
            for column, target in (
                ("staffing_credit_code", "staffing_credit_shift_id"),
                ("successor_day1_code", "successor_day1_id"),
                ("successor_day2_code", "successor_day2_id"),
            ):
                code = row[column]
                if code and code not in shifts_by_code:
                    raise ValueError(f"勤務コード {code} が参照先にありません")
                setattr(shift, target, shifts_by_code[code].id if code else None)

        session.execute(delete(EmployeeShiftCapability))
        for row_index, row in enumerate(
            workbook["勤務可否"].iter_rows(min_row=2, values_only=True), 2
        ):
            if not any(value not in {None, ""} for value in row):
                continue
            has_employee_name_column = _used_column_count(row) >= 6
            employee_key = str(row[0]).strip()
            shift_code = str(row[2 if has_employee_name_column else 1]).strip()
            employee = employees_by_id.get(employee_key) or employees_by_code.get(employee_key)
            if not employee or shift_code not in shifts_by_code:
                raise ValueError(f"勤務可否シート{row_index}行の職員または勤務が不明です")
            session.add(
                EmployeeShiftCapability(
                    employee_id=employee.id,
                    shift_type_id=shifts_by_code[shift_code].id,
                    auto_allowed=_as_bool(row[3 if has_employee_name_column else 2], True),
                    requested_allowed=_as_bool(row[4 if has_employee_name_column else 3], True),
                    cross_floor_allowed=_as_bool(row[5 if has_employee_name_column else 4]),
                )
            )
        session.flush()
        for employee in employees_by_id.values():
            sync_night_capabilities(session, employee)

        session.execute(delete(PartTimePattern))
        for row_index, row in enumerate(
            workbook["パート固定"].iter_rows(min_row=2, values_only=True), 2
        ):
            if not any(value not in {None, ""} for value in row):
                continue
            has_employee_name_column = _used_column_count(row) >= 6
            employee_key = str(row[0]).strip()
            weekday_index = 2 if has_employee_name_column else 1
            shift_index = 3 if has_employee_name_column else 2
            replacement_index = 4 if has_employee_name_column else 3
            active_index = 5 if has_employee_name_column else 4
            shift_code = str(row[shift_index]).strip()
            replacement_code = str(row[replacement_index]).strip()
            employee = employees_by_id.get(employee_key) or employees_by_code.get(employee_key)
            if (
                not employee
                or shift_code not in shifts_by_code
                or replacement_code not in shifts_by_code
            ):
                raise ValueError(f"パート固定シート{row_index}行の参照が不明です")
            session.add(
                PartTimePattern(
                    employee_id=employee.id,
                    weekday=int(row[weekday_index]),
                    shift_type_id=shifts_by_code[shift_code].id,
                    replacement_shift_type_id=shifts_by_code[replacement_code].id,
                    active=_as_bool(row[active_index], True),
                )
            )
        session.commit()
        return {
            "success": True,
            "employees": len(employee_rows),
            "shift_types": len(shift_rows),
        }
    except Exception as error:
        session.rollback()
        return {"success": False, "errors": [str(error)]}


def build_request_template(period_id: str) -> Path | None:
    session = get_session()
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return None
    employees = [
        employee
        for employee in session.scalars(
            select(Employee).order_by(Employee.display_order, Employee.code)
        ).all()
        if _employee_overlaps_period(employee, period)
    ]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "希望"
    dates: list[date] = []
    current = period.start_date
    while current <= period.end_date:
        dates.append(current)
        current = current.fromordinal(current.toordinal() + 1)
    sheet.append(
        [
            "勤務希望テンプレート",
            _period_month_label(period),
            "対象期間",
            _period_range_label(period),
        ]
    )
    sheet.append(["内部職員ID", "氏名", *dates])
    sheet.append(
        [
            REQUEST_WEEKDAY_ROW_LABEL,
            REQUEST_WEEKDAY_ROW_LABEL,
            *[JAPANESE_WEEKDAYS[target_date.weekday()] for target_date in dates],
        ]
    )
    requests = {
        (item.employee_id, item.target_date): item
        for item in session.scalars(
            select(ShiftRequest).where(ShiftRequest.period_id == period_id)
        ).all()
    }
    external_by_date = {
        item.target_date: item
        for item in session.scalars(
            select(ExternalNightLeader)
            .where(ExternalNightLeader.period_id == period_id)
            .order_by(ExternalNightLeader.target_date)
        ).all()
    }
    shifts = {item.id: item for item in session.scalars(select(ShiftType)).all()}
    sheet.append(
        [
            EXTERNAL_NIGHT_LEADER_ROW_ID,
            EXTERNAL_NIGHT_LEADER_LABEL,
            *[
                external_by_date[target_date].name
                if target_date in external_by_date
                else ""
                for target_date in dates
            ],
        ]
    )
    for employee in employees:
        row: list[Any] = [employee.id, employee.name]
        for target_date in dates:
            if not _employee_available_on_date(employee, target_date):
                row.append("")
                continue
            item = requests.get((employee.id, target_date))
            if not item:
                row.append("")
            elif item.request_type == RequestType.OFF:
                row.append("休")
            elif item.request_type == RequestType.PAID_LEAVE:
                row.append(shifts[item.shift_type_id].symbol if item.shift_type_id else "有")
            elif item.request_type == RequestType.GENERIC_NIGHT:
                row.append("夜")
            else:
                row.append(shifts[item.shift_type_id].symbol if item.shift_type_id else "")
        sheet.append(row)
    _style_header(sheet, row=2)
    _style_header(sheet, row=3)
    for column_index in range(3, len(dates) + 3):
        sheet.cell(2, column_index).number_format = "dd"
    sheet.freeze_panes = "C4"
    sheet.column_dimensions["A"].hidden = True
    _autosize(sheet, maximum=14)
    for column_index in range(3, len(dates) + 3):
        sheet.column_dimensions[get_column_letter(column_index)].width = 5
    guide = workbook.create_sheet("記号一覧")
    guide.append(["記号", "名称", "コード"])
    for shift in session.scalars(
        select(ShiftType).where(ShiftType.active).order_by(ShiftType.display_order)
    ).all():
        guide.append([shift.symbol, shift.name, shift.code])
    guide.append(["夜", "何らかの夜勤希望", "GENERIC_NIGHT"])
    _style_header(guide)
    _autosize(guide)
    path = _output_path(f"勤務希望_{_period_file_label(period)}.xlsx")
    workbook.save(path)
    return path


def _normalize_symbol(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value)).strip()
    aliases = {
        "3遅": "⑱",
        "遅F": "遅",
        "遅Ｆ": "遅",
    }
    return aliases.get(text, text)


def import_request_workbook(period_id: str, stream: BinaryIO) -> dict[str, Any]:
    session = get_session()
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return {"success": False, "errors": ["対象期間が見つかりません"]}
    try:
        workbook = load_workbook(stream, data_only=True)
    except Exception as error:
        return {"success": False, "errors": [f"Excelを開けません: {error}"]}
    if "希望" not in workbook.sheetnames:
        return {"success": False, "errors": ["希望シートがありません"]}
    sheet = workbook["希望"]
    expected_dates = []
    current = period.start_date
    while current <= period.end_date:
        expected_dates.append(current)
        current = current.fromordinal(current.toordinal() + 1)
    header_row_index = 0
    for row_index in range(1, min(sheet.max_row, 5) + 1):
        row_values = [cell.value for cell in sheet[row_index]]
        try:
            row_dates = [_as_date(value) for value in row_values[2:]]
        except ValueError:
            continue
        if row_dates == expected_dates:
            header_row_index = row_index
            break
    if not header_row_index:
        return {"success": False, "errors": ["日付列が対象期間テンプレートと一致しません"]}
    data_start_row = header_row_index + 1
    weekday_row = tuple(cell.value for cell in sheet[data_start_row])
    weekday_marker = str(_row_value(weekday_row, 1) or "").strip()
    if weekday_marker == REQUEST_WEEKDAY_ROW_LABEL:
        weekday_errors: list[str] = []
        for column_index, target_date in enumerate(expected_dates, 3):
            actual_label = str(_row_value(weekday_row, column_index - 1) or "").strip()
            expected_label = JAPANESE_WEEKDAYS[target_date.weekday()]
            if actual_label != expected_label:
                weekday_errors.append(
                    f"{get_column_letter(column_index)}列の曜日が対象期間と一致しません"
                    f"（期待: {expected_label}、入力: {actual_label or '空欄'}）"
                )
        if weekday_errors:
            return {"success": False, "errors": weekday_errors}
        data_start_row += 1
    employees = {
        item.id: item
        for item in session.scalars(select(Employee)).all()
    }
    shifts = session.scalars(select(ShiftType).where(ShiftType.active)).all()
    symbol_map: dict[str, list[ShiftType]] = {}
    for shift in shifts:
        symbol_map.setdefault(_normalize_symbol(shift.symbol), []).append(shift)
        symbol_map.setdefault(_normalize_symbol(shift.code), []).append(shift)
    parsed: list[ShiftRequest] = []
    parsed_external: list[ExternalNightLeader] = []
    external_row_seen = False
    errors: list[str] = []
    seen_employees: set[str] = set()
    for row_index, row in enumerate(
        sheet.iter_rows(min_row=data_start_row, values_only=True),
        data_start_row,
    ):
        if not any(value not in {None, ""} for value in row):
            continue
        employee_id = str(row[0]).strip() if row[0] else ""
        row_label = str(row[1]).strip() if len(row) > 1 and row[1] else ""
        if employee_id == EXTERNAL_NIGHT_LEADER_ROW_ID or row_label == EXTERNAL_NIGHT_LEADER_LABEL:
            external_row_seen = True
            for column_index, target_date in enumerate(expected_dates, 3):
                raw = row[column_index - 1] if column_index - 1 < len(row) else None
                name = str(raw).strip() if raw not in {None, ""} else ""
                if name:
                    parsed_external.append(
                        ExternalNightLeader(
                            period_id=period_id,
                            target_date=target_date,
                            name=name,
                        )
                    )
            continue
        employee = employees.get(employee_id)
        if not employee:
            errors.append(f"{row_index}行: 内部職員IDが不明です")
            continue
        if str(row[1]).strip() != employee.name:
            errors.append(f"{row_index}行: IDと氏名が一致しません")
        if employee_id in seen_employees:
            errors.append(f"{row_index}行: 同じ職員が重複しています")
        seen_employees.add(employee_id)
        for column_index, target_date in enumerate(expected_dates, 3):
            raw = row[column_index - 1] if column_index - 1 < len(row) else None
            if raw in {None, ""}:
                continue
            if not _employee_available_on_date(employee, target_date):
                errors.append(
                    f"{row_index}行{get_column_letter(column_index)}列: "
                    f"{employee.name}は{target_date.isoformat()}に在籍期間外です"
                )
                continue
            symbol = _normalize_symbol(raw)
            if symbol == "夜":
                parsed.append(
                    ShiftRequest(
                        period_id=period_id,
                        employee_id=employee_id,
                        target_date=target_date,
                        request_type=RequestType.GENERIC_NIGHT,
                        source="EXCEL",
                    )
                )
            elif symbol == "休":
                parsed.append(
                    ShiftRequest(
                        period_id=period_id,
                        employee_id=employee_id,
                        target_date=target_date,
                        request_type=RequestType.OFF,
                        source="EXCEL",
                    )
                )
            elif symbol == "有":
                parsed.append(
                    ShiftRequest(
                        period_id=period_id,
                        employee_id=employee_id,
                        target_date=target_date,
                        request_type=RequestType.PAID_LEAVE,
                        source="EXCEL",
                    )
                )
            else:
                candidates = list({item.id: item for item in symbol_map.get(symbol, [])}.values())
                if len(candidates) != 1:
                    errors.append(
                        f"{row_index}行{get_column_letter(column_index)}列: "
                        f"記号「{symbol}」を一意に判定できません"
                    )
                    continue
                shift = candidates[0]
                if (
                    shift.part_time_only
                    and employee.employment_type != EmploymentType.PART_TIME
                ) or not is_request_day_shift_allowed(employee, shift):
                    errors.append(
                        f"{row_index}行{get_column_letter(column_index)}列: "
                        f"{employee.name}には{shift.symbol}を入力できません"
                    )
                    continue
                request_type = (
                    RequestType.PAID_LEAVE
                    if shift.paid_leave_units and not shift.counts_as_work_day
                    else RequestType.SHIFT
                )
                parsed.append(
                    ShiftRequest(
                        period_id=period_id,
                        employee_id=employee_id,
                        target_date=target_date,
                        request_type=request_type,
                        shift_type_id=shift.id,
                        source="EXCEL",
                    )
                )
    if errors:
        return {"success": False, "errors": errors}
    try:
        create_backup_zip(reason="before-request-import")
        employee_ids = set(employees)
        session.execute(
            delete(ShiftRequest).where(
                ShiftRequest.period_id == period_id,
                ShiftRequest.employee_id.in_(employee_ids),
            )
        )
        if external_row_seen:
            session.execute(
                delete(ExternalNightLeader).where(
                    ExternalNightLeader.period_id == period_id
                )
            )
            session.add_all(parsed_external)
        session.add_all(parsed)
        session.commit()
        return {
            "success": True,
            "requests": len(parsed),
            "external_night_leaders": len(parsed_external),
        }
    except Exception as error:
        session.rollback()
        return {"success": False, "errors": [str(error)]}


def build_schedule_workbook(version_id: str) -> Path | None:
    session = get_session()
    version = session.scalar(
        select(ScheduleVersion)
        .where(ScheduleVersion.id == version_id)
        .options(
            selectinload(ScheduleVersion.period),
            selectinload(ScheduleVersion.assignments),
            selectinload(ScheduleVersion.warnings),
        )
    )
    if not version:
        return None
    employees = {
        item.id: item
        for item in session.scalars(
            select(Employee).order_by(Employee.display_order, Employee.code)
        ).all()
    }
    assignments = {
        (item.employee_id, item.target_date): item for item in version.assignments
    }
    dates: list[date] = []
    current = version.period.start_date
    while current <= version.period.end_date:
        dates.append(current)
        current = current.fromordinal(current.toordinal() + 1)
    external_rows = session.scalars(
        select(ExternalNightLeader)
        .where(ExternalNightLeader.period_id == version.period_id)
        .order_by(ExternalNightLeader.target_date)
    ).all()
    external_by_date = {item.target_date: item for item in external_rows}
    requests = {
        (item.employee_id, item.target_date): item
        for item in session.scalars(
            select(ShiftRequest).where(ShiftRequest.period_id == version.period_id)
        ).all()
    }
    part_defaults = {
        (item.employee_id, item.weekday): item
        for item in session.scalars(select(EmployeePartWeeklyDefault)).all()
    }
    part_nth_defaults = {
        (item.employee_id, item.nth, item.weekday): item
        for item in session.scalars(select(EmployeePartNthWeekdayDefault)).all()
    }

    workbook = Workbook()
    schedule = workbook.active
    schedule.title = "勤務表"
    schedule.append(
        [
            "勤務表",
            _period_month_label(version.period),
            "対象期間",
            _period_range_label(version.period),
            "版",
            version.version_number,
        ]
    )
    schedule_headers = ["氏名", *dates, "公休", "有休", "夜勤", "警告"]
    schedule.append(schedule_headers)
    schedule.append(
        [
            "外部夜勤リーダー",
            *[
                (external_by_date[target_date].name or "")
                if target_date in external_by_date
                else ""
                for target_date in dates
            ],
            "",
            "",
            "",
            "",
        ]
    )
    for employee in employees.values():
        rows = [assignments.get((employee.id, target_date)) for target_date in dates]
        if not any(rows):
            continue
        holiday_units = sum(_assignment_holiday_units(row) for row in rows if row)
        paid_units = sum(row.shift_type.paid_leave_units for row in rows if row)
        night_count = sum(
            row.shift_type.category == ShiftCategory.NIGHT for row in rows if row
        )
        warning_count = sum(
            warning.employee_id == employee.id for warning in version.warnings
        )
        row_index = schedule.max_row + 1
        schedule.append(
            [
                employee.name,
                *[_assignment_symbol(row) if row else "" for row in rows],
                holiday_units / 2,
                paid_units / 2,
                night_count,
                warning_count,
            ]
        )
        for date_index, target_date in enumerate(dates, start=2):
            request_row = requests.get((employee.id, target_date))
            if request_row and _is_changed_request_cell(
                employee,
                request_row,
                part_defaults,
                part_nth_defaults,
            ):
                schedule.cell(row_index, date_index).fill = REQUEST_FILL
    _style_header(schedule, row=2)
    for date_index in range(2, len(dates) + 2):
        schedule.cell(2, date_index).number_format = "m/d"
    _style_schedule_sheet(schedule, len(dates))
    schedule.freeze_panes = "B4"
    schedule.page_setup.orientation = "landscape"
    schedule.sheet_view.showGridLines = False

    warning_sheet = workbook.create_sheet("警告一覧")
    warning_sheet.append(["重要度", "コード", "職員", "日付", "内容", "詳細", "解決済み"])
    for warning in version.warnings:
        warning_sheet.append(
            [
                warning.severity,
                warning.code,
                employees[warning.employee_id].name if warning.employee_id else "",
                warning.target_date,
                warning.message,
                str(warning.details),
                warning.resolved,
            ]
        )
    _style_header(warning_sheet)
    for row in warning_sheet.iter_rows(min_row=2):
        for cell in row:
            cell.fill = WARNING_FILL

    external_sheet = workbook.create_sheet("外部応援一覧")
    external_sheet.append(["日付", "応援者", "メモ"])
    for item in external_rows:
        external_sheet.append([item.target_date, item.name, item.note])
    _style_header(external_sheet)

    conditions = workbook.create_sheet("生成条件")
    conditions.append(["項目", "値"])
    conditions.append(["対象期間", f"{version.period.start_date}～{version.period.end_date}"])
    conditions.append(["版", version.version_number])
    conditions.append(["状態", version.status.value])
    conditions.append(["ソルバー状態", version.solver_status.value])
    conditions.append(["生成時間（秒）", version.solver_seconds])
    conditions.append(["入力指紋", version.input_fingerprint])
    conditions.append(["一時緩和", str(version.relaxations)])
    _style_header(conditions)

    for sheet in workbook.worksheets:
        if sheet.title != "勤務表":
            _autosize(sheet)
    path = _output_path(
        f"勤務表_{_period_file_label(version.period)}_v{version.version_number}.xlsx"
    )
    workbook.save(path)
    return path
