from __future__ import annotations

import calendar
from datetime import date

from flask import Blueprint, Response, current_app, jsonify, request, send_file
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from shift_planner.db import get_session
from shift_planner.domain import (
    AssignmentSource,
    EmploymentType,
    PeriodStatus,
    RequestType,
    ShiftCategory,
    VersionStatus,
)
from shift_planner.models import (
    Assignment,
    Employee,
    EmployeePartNthWeekdayDefault,
    EmployeePartWeeklyDefault,
    EmployeeShiftAllowList,
    EmployeeShiftBan,
    EmployeeShiftCategoryBan,
    EmployeeShiftCategorySequenceBan,
    EmployeeShiftSequenceBan,
    EmployeeWeekdayShiftCategoryBan,
    EmployeeWeekdayShiftBan,
    ExternalNightLeader,
    PartTimePattern,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ScheduleVersion,
    ShiftRequest,
    ShiftType,
    StaffingGroupRule,
    StaffingRule,
)
from shift_planner.schemas import (
    AbsencePayload,
    EditVersionPayload,
    EmployeeBatchPayload,
    EmployeeOrderPayload,
    EmployeePayload,
    EmployeeRestrictionPayload,
    ExternalNightLeaderPayload,
    GeneratePayload,
    LocalRegeneratePayload,
    PartTimePatternPayload,
    PartWeeklyDefaultsPayload,
    PeriodDefaultsPayload,
    PeriodEmployeeSettingPayload,
    PeriodPayload,
    ShiftRequestPayload,
    ShiftTypeBatchPayload,
    ShiftTypePayload,
    StaffingGroupRuleBatchPayload,
    StaffingRuleBatchPayload,
    StaffingRulePayload,
)
from shift_planner.services.employees import next_employee_code, sync_night_capabilities
from shift_planner.services.precheck import (
    adjust_period_holiday_targets_to_fixed_requests,
    adjust_period_paid_leave_targets_to_fixed_requests,
    precheck_context,
    requested_shift_constraint_issues,
    suggestions_from_precheck,
)
from shift_planner.services.period_settings import ensure_period_employee_settings
from shift_planner.services.request_day_shifts import (
    is_request_day_shift_allowed,
)
from shift_planner.services.scheduling_context import SchedulingInputError, load_context
from shift_planner.services.staffing_group_relaxations import (
    validate_staffing_group_relaxations,
)

api = Blueprint("api", __name__)


def _employee_within_employment_dates(employee: Employee, target_date: date) -> bool:
    if employee.hired_on and target_date < employee.hired_on:
        return False
    if employee.retired_on and target_date > employee.retired_on:
        return False
    return True


def _assignments_with_parent_changes(session: Session, version: ScheduleVersion) -> list[dict]:
    parent_assignments: dict[tuple[str, date], str] = {}
    if version.parent_version_id:
        parent_assignments = {
            (assignment.employee_id, assignment.target_date): assignment.shift_type_id
            for assignment in session.scalars(
                select(Assignment).where(Assignment.version_id == version.parent_version_id)
            )
        }
    absence_base_assignments: dict[tuple[str, date], str] = {}
    absence_base_version_id = _absence_base_version_id(session, version)
    if absence_base_version_id:
        absence_base_assignments = {
            (assignment.employee_id, assignment.target_date): assignment.shift_type_id
            for assignment in session.scalars(
                select(Assignment).where(Assignment.version_id == absence_base_version_id)
            )
        }
    return [
        {
            **assignment.to_dict(),
            "is_changed_from_parent": bool(
                parent_assignments
                and parent_assignments.get((assignment.employee_id, assignment.target_date))
                != assignment.shift_type_id
            ),
            "is_changed_from_absence_base": bool(
                absence_base_assignments
                and absence_base_assignments.get((assignment.employee_id, assignment.target_date))
                != assignment.shift_type_id
            ),
        }
        for assignment in version.assignments
    ]


def _version_has_absence_assignment(session: Session, version_id: str) -> bool:
    return bool(
        session.scalar(
            select(Assignment.id)
            .where(
                Assignment.version_id == version_id,
                Assignment.source == AssignmentSource.ABSENCE,
            )
            .limit(1)
        )
    )


def _absence_base_version_id(session: Session, version: ScheduleVersion) -> str | None:
    if not _version_has_absence_assignment(session, version.id):
        return None
    current = version
    while current.parent_version_id:
        parent = session.get(ScheduleVersion, current.parent_version_id)
        if not parent:
            return current.parent_version_id
        if not _version_has_absence_assignment(session, parent.id):
            return parent.id
        current = parent
    return None


def _format_holiday_adjustment_message(adjustments: list[dict]) -> str:
    if not adjustments:
        return ""
    if len(adjustments) == 1:
        item = adjustments[0]
        return (
            f"{item['employee_name']}の職員別公休を"
            f"{item['to_days']:g}日に補正しました。"
        )
    return f"{len(adjustments)}名の職員別公休を固定公休数に合わせて補正しました。"


def _format_paid_leave_adjustment_message(adjustments: list[dict]) -> str:
    if not adjustments:
        return ""
    if len(adjustments) == 1:
        item = adjustments[0]
        return (
            f"{item['employee_name']}の職員別有休を"
            f"{item['to_days']:g}日に補正しました。"
        )
    return f"{len(adjustments)}名の職員別有休を希望数に合わせて補正しました。"


@api.after_request
def mark_local_changes(response: Response) -> Response:
    return response


def validation_error(error: ValidationError) -> tuple[Response, int]:
    return (
        jsonify(
            {
                "error": "入力値が不正です",
                "details": error.errors(include_context=False),
            }
        ),
        400,
    )


def generation_relaxation_error(message: str) -> tuple[Response, int]:
    return jsonify({"error": message}), 422


def prepare_generation_relaxations(
    session: Session,
    period_id: str,
    payload: GeneratePayload,
) -> tuple[
    dict[tuple[str, date], int],
    list[dict],
    dict[str, list[dict]],
] | tuple[None, None, tuple[Response, int]]:
    ensure_period_employee_settings(session, period_id)
    try:
        base_context = load_context(session, period_id)
    except SchedulingInputError as error:
        return None, None, (
            jsonify(
                {
                    "status": "ERROR",
                    "message": "\n".join(error.messages),
                    "errors": error.messages,
                }
            ),
            422,
        )
    relaxation_map, relaxation_items, relaxation_error = validate_staffing_group_relaxations(
        base_context,
        payload.staffing_group_relaxations,
    )
    if relaxation_error:
        return None, None, generation_relaxation_error(relaxation_error)
    context = (
        load_context(session, period_id, staffing_group_relaxations=relaxation_map)
        if relaxation_map
        else base_context
    )
    precheck = precheck_context(context)
    return (
        relaxation_map,
        relaxation_items,
        {**precheck, "suggestions": suggestions_from_precheck(precheck["issues"])},
    )


def not_found(message: str) -> tuple[Response, int]:
    return jsonify({"error": message}), 404


def batch_validation_response(error: Exception) -> tuple[Response, int]:
    details = getattr(error, "details", [])
    return jsonify({"error": "入力値が不正です", "details": details}), 400


def batch_schema_validation_response(error: ValidationError) -> tuple[Response, int]:
    details = []
    for item in error.errors(include_context=False):
        location = list(item.get("loc", ()))
        row = location[1] + 1 if len(location) > 1 and location[0] == "items" else 0
        field = str(location[-1]) if location else "payload"
        details.append(
            {
                "row": row,
                "target_id": None,
                "field": field,
                "cell": f"{row}:{field}",
                "message": item.get("msg", "入力値が不正です"),
            }
        )
    return jsonify({"error": "入力値が不正です", "details": details}), 400


@api.errorhandler(IntegrityError)
def handle_integrity_error(error: IntegrityError) -> tuple[Response, int]:
    get_session().rollback()
    return jsonify({"error": "重複または参照制約により保存できません", "details": str(error.orig)}), 409


@api.get("/health")
def health() -> Response:
    session = get_session()
    session.execute(select(1))
    return jsonify({"status": "ok"})


@api.post("/browser/heartbeat")
def browser_heartbeat() -> Response:
    from shift_planner.services.browser_lifecycle import record_browser_heartbeat

    return jsonify(record_browser_heartbeat(current_app))


@api.post("/browser/closed")
def browser_closed() -> Response:
    from shift_planner.services.browser_lifecycle import record_browser_closed

    return jsonify(record_browser_closed(current_app))


@api.get("/bootstrap")
def bootstrap() -> Response:
    session = get_session()
    employees = session.scalars(
        select(Employee).order_by(Employee.display_order, Employee.code)
    ).all()
    shifts = session.scalars(
        select(ShiftType).order_by(ShiftType.display_order, ShiftType.code)
    ).all()
    periods = session.scalars(
        select(SchedulePeriod).order_by(SchedulePeriod.start_date.desc())
    ).all()
    return jsonify(
        {
            "employees": [item.to_dict() for item in employees],
            "shift_types": [item.to_dict() for item in shifts],
            "periods": [item.to_dict() for item in periods],
        }
    )


@api.get("/employees")
def list_employees() -> Response:
    employees = get_session().scalars(
        select(Employee).order_by(Employee.display_order, Employee.code)
    ).all()
    return jsonify([item.to_dict() for item in employees])


@api.get("/employees/setting-summaries")
def list_employee_setting_summaries() -> Response:
    session = get_session()
    employee_ids = session.scalars(
        select(Employee.id).order_by(Employee.display_order, Employee.code)
    ).all()
    restriction_models = [
        EmployeeShiftBan,
        EmployeeShiftCategoryBan,
        EmployeeShiftSequenceBan,
        EmployeeShiftCategorySequenceBan,
        EmployeeWeekdayShiftBan,
        EmployeeWeekdayShiftCategoryBan,
    ]
    restricted_employee_ids: set[str] = set()
    for model in restriction_models:
        restricted_employee_ids.update(
            session.scalars(select(model.employee_id).distinct()).all()
        )
    default_employee_ids: set[str] = set()
    default_employee_ids.update(
        session.scalars(
            select(EmployeePartWeeklyDefault.employee_id)
            .where(
                (EmployeePartWeeklyDefault.request_type.is_not(None))
                | (EmployeePartWeeklyDefault.shift_type_id.is_not(None))
            )
            .distinct()
        ).all()
    )
    default_employee_ids.update(
        session.scalars(
            select(EmployeePartNthWeekdayDefault.employee_id)
            .where(
                (EmployeePartNthWeekdayDefault.request_type.is_not(None))
                | (EmployeePartNthWeekdayDefault.shift_type_id.is_not(None))
            )
            .distinct()
        ).all()
    )
    default_employee_ids.update(
        session.scalars(select(EmployeeShiftAllowList.employee_id).distinct()).all()
    )
    return jsonify(
        [
            {
                "employee_id": employee_id,
                "has_restrictions": employee_id in restricted_employee_ids,
                "has_weekday_defaults": employee_id in default_employee_ids,
            }
            for employee_id in employee_ids
        ]
    )


@api.post("/employees")
def create_employee() -> tuple[Response, int]:
    try:
        payload = EmployeePayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    session = get_session()
    data = payload.model_dump()
    data["code"] = next_employee_code(session)
    if data["display_order"] is None:
        data["display_order"] = (
            session.scalar(select(func.max(Employee.display_order))) or 0
        ) + 10
    employee = Employee(**data)
    session.add(employee)
    session.flush()
    sync_night_capabilities(session, employee)
    periods = session.scalars(
        select(SchedulePeriod).where(
            SchedulePeriod.status.in_([PeriodStatus.DRAFT, PeriodStatus.ACTIVE])
        )
    ).all()
    for period in periods:
        holiday_overridden = employee.default_holiday_target_units > 0
        session.add(
            PeriodEmployeeSetting(
                period_id=period.id,
                employee_id=employee.id,
                holiday_target_units=(
                    employee.default_holiday_target_units
                    if holiday_overridden
                    else period.default_holiday_target_units
                ),
                paid_leave_target_units=employee.default_paid_leave_target_units,
                holiday_overridden=holiday_overridden,
            )
        )
    session.commit()
    return jsonify(employee.to_dict()), 201


@api.put("/employees/batch")
def update_employees_batch() -> Response | tuple[Response, int]:
    from shift_planner.services.master_batch import BatchValidationError, apply_employee_batch

    try:
        payload = EmployeeBatchPayload.model_validate(request.get_json())
        return jsonify(apply_employee_batch(get_session(), payload))
    except ValidationError as error:
        return batch_schema_validation_response(error)
    except BatchValidationError as error:
        get_session().rollback()
        return batch_validation_response(error)


@api.put("/employees/<employee_id>")
def update_employee(employee_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    employee = session.get(Employee, employee_id)
    if not employee:
        return not_found("職員が見つかりません")
    try:
        payload = EmployeePayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    for key, value in payload.model_dump().items():
        if key == "code":
            continue
        if key == "display_order" and value is None:
            continue
        setattr(employee, key, value)
    sync_night_capabilities(session, employee)
    session.commit()
    return jsonify(employee.to_dict())


@api.delete("/employees/<employee_id>")
def delete_employee(employee_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    employee = session.get(Employee, employee_id)
    if not employee:
        return not_found("職員が見つかりません")
    if session.scalar(
        select(func.count(Assignment.id)).where(Assignment.employee_id == employee_id)
    ):
        return (
            jsonify(
                {
                    "error": (
                        "生成済みシフトに含まれる職員は削除できません。"
                        "シフト対象外にしてください"
                    )
                }
            ),
            409,
        )
    session.delete(employee)
    session.commit()
    return jsonify({"deleted": employee_id})


@api.put("/employees/order")
def update_employee_order() -> Response | tuple[Response, int]:
    try:
        payload = EmployeeOrderPayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    if len(payload.employee_ids) != len(set(payload.employee_ids)):
        return jsonify({"error": "職員順序に重複があります"}), 400
    session = get_session()
    employees = {
        item.id: item
        for item in session.scalars(
            select(Employee).where(Employee.id.in_(payload.employee_ids))
        ).all()
    }
    if len(employees) != len(payload.employee_ids):
        return jsonify({"error": "職員順序に無効な職員IDがあります"}), 400
    for index, employee_id in enumerate(payload.employee_ids, start=1):
        employees[employee_id].display_order = index * 10
    session.commit()
    return jsonify({"updated": len(payload.employee_ids)})


def _apply_part_weekly_defaults(
    session: Session,
    period: SchedulePeriod,
    employees: list[Employee],
) -> int:
    inserted = 0
    default_map = {
        (item.employee_id, item.weekday): item
        for item in session.scalars(
            select(EmployeePartWeeklyDefault).where(
                EmployeePartWeeklyDefault.employee_id.in_([employee.id for employee in employees])
            )
        ).all()
    }
    nth_default_map = {
        (item.employee_id, item.nth, item.weekday): item
        for item in session.scalars(
            select(EmployeePartNthWeekdayDefault).where(
                EmployeePartNthWeekdayDefault.employee_id.in_(
                    [employee.id for employee in employees]
                )
            )
        ).all()
    }
    current = period.start_date
    while current <= period.end_date:
        weekday = current.weekday()
        nth = ((current.day - 1) // 7) + 1
        for employee in employees:
            default = nth_default_map.get((employee.id, nth, weekday))
            if default is None:
                default = default_map.get((employee.id, weekday))
            if not default or default.request_type is None:
                continue
            session.add(
                ShiftRequest(
                    period_id=period.id,
                    employee_id=employee.id,
                    target_date=current,
                    request_type=default.request_type,
                    shift_type_id=default.shift_type_id,
                    source="PART_DEFAULT",
                )
            )
            inserted += 1
        current = current.fromordinal(current.toordinal() + 1)
    return inserted


def _restriction_category(value: object, errors: list[str], label: str) -> ShiftCategory | None:
    try:
        category = ShiftCategory(str(value))
    except ValueError:
        errors.append(f"{label}の勤務分類が不正です: {value}")
        return None
    if category == ShiftCategory.ABSENCE:
        errors.append(f"{label}に欠勤分類は指定できません")
        return None
    return category


def _restriction_target(
    item: dict,
    shift_key: str,
    category_key: str,
    shift_ids: set[str],
    errors: list[str],
    label: str,
) -> tuple[str | None, ShiftCategory | None]:
    shift_value = item.get(shift_key)
    category_value = item.get(category_key)
    has_shift = shift_value not in {None, ""}
    has_category = category_value not in {None, ""}
    if has_shift == has_category:
        errors.append(f"{label}は勤務区分または勤務分類のどちらか一方を指定してください")
        return None, None
    if has_shift:
        shift_id = str(shift_value)
        if shift_id not in shift_ids:
            errors.append(f"{label}の勤務区分が見つかりません: {shift_id}")
            return None, None
        return shift_id, None
    return None, _restriction_category(category_value, errors, label)


@api.put("/employees/<employee_id>/capabilities")
def update_capabilities(employee_id: str) -> Response | tuple[Response, int]:
    _ = employee_id
    return jsonify({"error": "勤務能力APIは廃止されました"}), 410


@api.put("/capabilities/batch")
def update_capabilities_batch() -> Response | tuple[Response, int]:
    return jsonify({"error": "勤務能力APIは廃止されました"}), 410


@api.get("/employees/<employee_id>/capabilities")
def list_capabilities(employee_id: str) -> Response | tuple[Response, int]:
    _ = employee_id
    return jsonify({"error": "勤務能力APIは廃止されました"}), 410


@api.get("/capabilities")
def list_all_capabilities() -> Response:
    return jsonify({"error": "勤務能力APIは廃止されました"}), 410


@api.get("/employees/<employee_id>/restrictions")
def get_employee_restrictions(employee_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    employee = session.scalar(
        select(Employee)
        .where(Employee.id == employee_id)
        .options(
            selectinload(Employee.shift_bans),
            selectinload(Employee.shift_allow_list),
            selectinload(Employee.shift_category_bans),
            selectinload(Employee.sequence_bans),
            selectinload(Employee.category_sequence_bans),
            selectinload(Employee.weekday_bans),
            selectinload(Employee.weekday_category_bans),
        )
    )
    if not employee:
        return not_found("職員が見つかりません")
    return jsonify(
        {
            "shift_bans": sorted(item.shift_type_id for item in employee.shift_bans),
            "allowed_shift_types": sorted(
                item.shift_type_id for item in employee.shift_allow_list
            ),
            "category_bans": sorted(
                (item.category.value for item in employee.shift_category_bans)
            ),
            "sequence_bans": [
                {
                    "preceding_shift_type_id": item.preceding_shift_type_id,
                    "following_shift_type_id": item.following_shift_type_id,
                }
                for item in sorted(
                    employee.sequence_bans,
                    key=lambda row: (row.preceding_shift_type_id, row.following_shift_type_id),
                )
            ]
            + [
                {
                    **(
                        {"preceding_shift_type_id": item.preceding_shift_type_id}
                        if item.preceding_shift_type_id
                        else {"preceding_category": item.preceding_category.value}
                    ),
                    **(
                        {"following_shift_type_id": item.following_shift_type_id}
                        if item.following_shift_type_id
                        else {"following_category": item.following_category.value}
                    ),
                }
                for item in sorted(
                    employee.category_sequence_bans,
                    key=lambda row: (
                        row.preceding_shift_type_id or "",
                        row.preceding_category.value if row.preceding_category else "",
                        row.following_shift_type_id or "",
                        row.following_category.value if row.following_category else "",
                    ),
                )
            ],
            "weekday_bans": [
                {
                    "nth": item.nth,
                    "weekday": item.weekday,
                    "shift_type_id": item.shift_type_id,
                }
                for item in sorted(
                    employee.weekday_bans,
                    key=lambda row: (row.nth, row.weekday, row.shift_type_id),
                )
            ]
            + [
                {
                    "nth": item.nth,
                    "weekday": item.weekday,
                    "category": item.category.value,
                }
                for item in sorted(
                    employee.weekday_category_bans,
                    key=lambda row: (row.nth, row.weekday, row.category.value),
                )
            ],
        }
    )


@api.put("/employees/<employee_id>/restrictions")
def put_employee_restrictions(employee_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    if not session.get(Employee, employee_id):
        return not_found("職員が見つかりません")
    try:
        payload = EmployeeRestrictionPayload.model_validate(request.get_json() or {})
    except ValidationError as error:
        return validation_error(error)
    shifts_by_id = {item.id: item for item in session.scalars(select(ShiftType)).all()}
    shift_ids = set(shifts_by_id)
    errors: list[str] = []
    for shift_id in payload.shift_bans:
        if shift_id not in shift_ids:
            errors.append(f"勤務区分が見つかりません: {shift_id}")
    for shift_id in payload.allowed_shift_types:
        shift = shifts_by_id.get(shift_id)
        if not shift:
            errors.append(f"勤務区分が見つかりません: {shift_id}")
        elif not shift.counts_as_work_day:
            errors.append(f"勤務種既定には勤務日扱いの勤務だけを指定できます: {shift.symbol}")
    for category in payload.category_bans:
        if category == ShiftCategory.ABSENCE:
            errors.append("勤務種禁止に欠勤分類は指定できません")
    sequence_shift_rows: set[tuple[str, str]] = set()
    sequence_category_rows: set[
        tuple[str | None, ShiftCategory | None, str | None, ShiftCategory | None]
    ] = set()
    for item in payload.sequence_bans:
        preceding_shift, preceding_category = _restriction_target(
            item,
            "preceding_shift_type_id",
            "preceding_category",
            shift_ids,
            errors,
            "前勤務",
        )
        following_shift, following_category = _restriction_target(
            item,
            "following_shift_type_id",
            "following_category",
            shift_ids,
            errors,
            "後勤務",
        )
        if preceding_shift and following_shift:
            sequence_shift_rows.add((preceding_shift, following_shift))
        elif preceding_shift or preceding_category or following_shift or following_category:
            sequence_category_rows.add(
                (preceding_shift, preceding_category, following_shift, following_category)
            )
    weekday_shift_rows: set[tuple[int, int, str]] = set()
    weekday_category_rows: set[tuple[int, int, ShiftCategory]] = set()
    for item in payload.weekday_bans:
        nth = int(item.get("nth", 0))
        weekday = int(item.get("weekday", -1))
        if nth < 0 or nth > 5 or weekday < 0 or weekday > 6:
            errors.append("曜日禁止のnth/weekdayが範囲外です")
            continue
        shift_id, category = _restriction_target(
            item,
            "shift_type_id",
            "category",
            shift_ids,
            errors,
            "曜日禁止",
        )
        if shift_id:
            weekday_shift_rows.add((nth, weekday, shift_id))
        elif category:
            weekday_category_rows.add((nth, weekday, category))
    if errors:
        return jsonify({"error": "制約設定が不正です", "details": errors}), 400

    session.execute(delete(EmployeeShiftBan).where(EmployeeShiftBan.employee_id == employee_id))
    session.execute(
        delete(EmployeeShiftAllowList).where(
            EmployeeShiftAllowList.employee_id == employee_id
        )
    )
    session.execute(
        delete(EmployeeShiftCategoryBan).where(
            EmployeeShiftCategoryBan.employee_id == employee_id
        )
    )
    session.execute(
        delete(EmployeeShiftSequenceBan).where(
            EmployeeShiftSequenceBan.employee_id == employee_id
        )
    )
    session.execute(
        delete(EmployeeShiftCategorySequenceBan).where(
            EmployeeShiftCategorySequenceBan.employee_id == employee_id
        )
    )
    session.execute(
        delete(EmployeeWeekdayShiftBan).where(
            EmployeeWeekdayShiftBan.employee_id == employee_id
        )
    )
    session.execute(
        delete(EmployeeWeekdayShiftCategoryBan).where(
            EmployeeWeekdayShiftCategoryBan.employee_id == employee_id
        )
    )
    for shift_id in sorted(set(payload.shift_bans)):
        session.add(EmployeeShiftBan(employee_id=employee_id, shift_type_id=shift_id))
    for shift_id in sorted(set(payload.allowed_shift_types)):
        session.add(EmployeeShiftAllowList(employee_id=employee_id, shift_type_id=shift_id))
    for category in sorted(set(payload.category_bans), key=lambda item: item.value):
        session.add(EmployeeShiftCategoryBan(employee_id=employee_id, category=category))
    for preceding_shift, following_shift in sorted(sequence_shift_rows):
        session.add(
            EmployeeShiftSequenceBan(
                employee_id=employee_id,
                preceding_shift_type_id=preceding_shift,
                following_shift_type_id=following_shift,
            )
        )
    for (
        preceding_shift,
        preceding_category,
        following_shift,
        following_category,
    ) in sorted(
        sequence_category_rows,
        key=lambda item: (
            item[0] or "",
            item[1].value if item[1] else "",
            item[2] or "",
            item[3].value if item[3] else "",
        ),
    ):
        session.add(
            EmployeeShiftCategorySequenceBan(
                employee_id=employee_id,
                preceding_shift_type_id=preceding_shift,
                preceding_category=preceding_category,
                following_shift_type_id=following_shift,
                following_category=following_category,
            )
        )
    for nth, weekday, shift_id in sorted(weekday_shift_rows):
        session.add(
            EmployeeWeekdayShiftBan(
                employee_id=employee_id,
                nth=nth,
                weekday=weekday,
                shift_type_id=shift_id,
            )
        )
    for nth, weekday, category in sorted(
        weekday_category_rows, key=lambda item: (item[0], item[1], item[2].value)
    ):
        session.add(
            EmployeeWeekdayShiftCategoryBan(
                employee_id=employee_id,
                nth=nth,
                weekday=weekday,
                category=category,
            )
        )
    session.commit()
    return jsonify({"updated": employee_id})


@api.get("/employees/<employee_id>/part-weekly-defaults")
def get_part_weekly_defaults(employee_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    if not session.get(Employee, employee_id):
        return not_found("職員が見つかりません")
    rows = session.scalars(
        select(EmployeePartWeeklyDefault)
        .where(EmployeePartWeeklyDefault.employee_id == employee_id)
        .order_by(EmployeePartWeeklyDefault.weekday)
    ).all()
    nth_rows = session.scalars(
        select(EmployeePartNthWeekdayDefault)
        .where(EmployeePartNthWeekdayDefault.employee_id == employee_id)
        .order_by(EmployeePartNthWeekdayDefault.nth, EmployeePartNthWeekdayDefault.weekday)
    ).all()
    return jsonify(
        {
            "items": [
                {
                    "weekday": item.weekday,
                    "request_type": item.request_type.value if item.request_type else None,
                    "shift_type_id": item.shift_type_id,
                }
                for item in rows
            ],
            "nth_items": [
                {
                    "nth": item.nth,
                    "weekday": item.weekday,
                    "request_type": item.request_type.value if item.request_type else None,
                    "shift_type_id": item.shift_type_id,
                }
                for item in nth_rows
            ],
        }
    )


@api.put("/employees/<employee_id>/part-weekly-defaults")
def put_part_weekly_defaults(employee_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    if not session.get(Employee, employee_id):
        return not_found("職員が見つかりません")
    try:
        payload = PartWeeklyDefaultsPayload.model_validate(request.get_json() or {})
    except ValidationError as error:
        return validation_error(error)
    weekly_keys = {item.weekday for item in payload.items}
    nth_keys = {(item.nth, item.weekday) for item in payload.nth_items}
    if len(weekly_keys) != len(payload.items) or len(nth_keys) != len(payload.nth_items):
        return jsonify({"error": "曜日既定が重複しています"}), 400
    shifts_by_id = {item.id: item for item in session.scalars(select(ShiftType)).all()}
    shift_ids = set(shifts_by_id)
    for item in [*payload.items, *payload.nth_items]:
        if item.shift_type_id and item.shift_type_id not in shift_ids:
            return jsonify({"error": "曜日既定の勤務区分が見つかりません"}), 400
    session.execute(
        delete(EmployeePartWeeklyDefault).where(
            EmployeePartWeeklyDefault.employee_id == employee_id
        )
    )
    session.execute(
        delete(EmployeePartNthWeekdayDefault).where(
            EmployeePartNthWeekdayDefault.employee_id == employee_id
        )
    )
    for item in payload.items:
        session.add(
            EmployeePartWeeklyDefault(
                employee_id=employee_id,
                weekday=item.weekday,
                request_type=item.request_type,
                shift_type_id=item.shift_type_id,
            )
        )
    for item in payload.nth_items:
        session.add(
            EmployeePartNthWeekdayDefault(
                employee_id=employee_id,
                nth=item.nth,
                weekday=item.weekday,
                request_type=item.request_type,
                shift_type_id=item.shift_type_id,
            )
        )
    session.commit()
    return jsonify({"updated": len(payload.items) + len(payload.nth_items)})


@api.get("/shift-types")
def list_shift_types() -> Response:
    shifts = get_session().scalars(
        select(ShiftType).order_by(ShiftType.display_order, ShiftType.code)
    ).all()
    return jsonify([item.to_dict() for item in shifts])


@api.post("/shift-types")
def create_shift_type() -> tuple[Response, int]:
    try:
        payload = ShiftTypePayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    shift = ShiftType(**payload.model_dump())
    session = get_session()
    session.add(shift)
    session.commit()
    return jsonify(shift.to_dict()), 201


@api.put("/shift-types/batch")
def update_shift_types_batch() -> Response | tuple[Response, int]:
    from shift_planner.services.master_batch import BatchValidationError, apply_shift_type_batch

    try:
        payload = ShiftTypeBatchPayload.model_validate(request.get_json())
        return jsonify(apply_shift_type_batch(get_session(), payload))
    except ValidationError as error:
        return batch_schema_validation_response(error)
    except BatchValidationError as error:
        get_session().rollback()
        return batch_validation_response(error)


@api.put("/shift-types/<shift_type_id>")
def update_shift_type(shift_type_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    shift = session.get(ShiftType, shift_type_id)
    if not shift:
        return not_found("勤務区分が見つかりません")
    try:
        payload = ShiftTypePayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    for key, value in payload.model_dump().items():
        setattr(shift, key, value)
    session.commit()
    return jsonify(shift.to_dict())


@api.get("/periods")
def list_periods() -> Response:
    periods = get_session().scalars(
        select(SchedulePeriod).order_by(SchedulePeriod.start_date.desc())
    ).all()
    return jsonify([item.to_dict() for item in periods])


@api.post("/periods")
def create_period() -> tuple[Response, int]:
    try:
        payload = PeriodPayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    start = date(payload.year, payload.month, 16)
    if start.month == 12:
        end = date(start.year + 1, 1, 15)
    else:
        end = date(start.year, start.month + 1, 15)
    period = SchedulePeriod(
        start_date=start,
        end_date=end,
        status=PeriodStatus.DRAFT,
        default_max_consecutive_days=payload.default_max_consecutive_days,
        default_holiday_target_units=payload.default_holiday_target_units,
    )
    session = get_session()
    session.add(period)
    session.flush()
    employees = session.scalars(
        select(Employee)
        .where(Employee.active)
        .order_by(Employee.display_order, Employee.code)
    ).all()
    for employee in employees:
        holiday_overridden = employee.default_holiday_target_units > 0
        session.add(
            PeriodEmployeeSetting(
                period_id=period.id,
                employee_id=employee.id,
                holiday_target_units=(
                    employee.default_holiday_target_units
                    if holiday_overridden
                    else period.default_holiday_target_units
                ),
                paid_leave_target_units=employee.default_paid_leave_target_units,
                holiday_overridden=holiday_overridden,
            )
        )
    _apply_part_weekly_defaults(session, period, employees)
    adjustments = adjust_period_holiday_targets_to_fixed_requests(session, period.id)
    paid_leave_adjustments = adjust_period_paid_leave_targets_to_fixed_requests(
        session, period.id
    )
    session.commit()
    return jsonify(
        {
            **period.to_dict(),
            "holiday_adjustments": adjustments,
            "holiday_adjustment_message": _format_holiday_adjustment_message(adjustments),
            "paid_leave_adjustments": paid_leave_adjustments,
            "paid_leave_adjustment_message": _format_paid_leave_adjustment_message(
                paid_leave_adjustments
            ),
        }
    ), 201


@api.get("/periods/<period_id>")
def get_period(period_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    period = session.scalar(
        select(SchedulePeriod)
        .where(SchedulePeriod.id == period_id)
        .options(
            selectinload(SchedulePeriod.employee_settings),
            selectinload(SchedulePeriod.requests),
            selectinload(SchedulePeriod.versions),
        )
    )
    if not period:
        return not_found("対象期間が見つかりません")
    rules = session.scalars(select(StaffingRule).where(StaffingRule.active)).all()
    group_rules = session.scalars(
        select(StaffingGroupRule)
        .where(StaffingGroupRule.active)
        .options(selectinload(StaffingGroupRule.members))
    ).all()
    external_leaders = session.scalars(
        select(ExternalNightLeader)
        .where(ExternalNightLeader.period_id == period_id)
        .order_by(ExternalNightLeader.target_date)
    ).all()
    period_employee_ids = {item.employee_id for item in period.employee_settings}
    employee_ids = set(session.scalars(select(Employee.id)).all())
    default_employee_ids = period_employee_ids | employee_ids
    part_weekly_defaults = (
        session.scalars(
            select(EmployeePartWeeklyDefault)
            .where(EmployeePartWeeklyDefault.employee_id.in_(default_employee_ids))
            .order_by(EmployeePartWeeklyDefault.employee_id, EmployeePartWeeklyDefault.weekday)
        ).all()
        if default_employee_ids
        else []
    )
    part_nth_weekday_defaults = (
        session.scalars(
            select(EmployeePartNthWeekdayDefault)
            .where(EmployeePartNthWeekdayDefault.employee_id.in_(default_employee_ids))
            .order_by(
                EmployeePartNthWeekdayDefault.employee_id,
                EmployeePartNthWeekdayDefault.nth,
                EmployeePartNthWeekdayDefault.weekday,
            )
        ).all()
        if default_employee_ids
        else []
    )
    return jsonify(
        {
            **period.to_dict(),
            "employee_settings": [
                {
                    "employee_id": item.employee_id,
                    "holiday_target_units": item.holiday_target_units,
                    "paid_leave_target_units": item.paid_leave_target_units,
                    "max_consecutive_days_override": item.max_consecutive_days_override,
                    "holiday_overridden": item.holiday_overridden,
                }
                for item in period.employee_settings
            ],
            "requests": [item.to_dict() for item in period.requests],
            "versions": [item.to_dict() for item in period.versions],
            "part_weekly_defaults": [
                {
                    "employee_id": item.employee_id,
                    "weekday": item.weekday,
                    "request_type": item.request_type.value if item.request_type else None,
                    "shift_type_id": item.shift_type_id,
                }
                for item in part_weekly_defaults
            ],
            "part_nth_weekday_defaults": [
                {
                    "employee_id": item.employee_id,
                    "nth": item.nth,
                    "weekday": item.weekday,
                    "request_type": item.request_type.value if item.request_type else None,
                    "shift_type_id": item.shift_type_id,
                }
                for item in part_nth_weekday_defaults
            ],
            "staffing_rules": [item.to_dict() for item in rules],
            "staffing_group_rules": [item.to_dict() for item in group_rules],
            "external_night_leaders": [
                {
                    "target_date": item.target_date.isoformat(),
                    "name": item.name,
                    "note": item.note,
                }
                for item in external_leaders
            ],
        }
    )


@api.delete("/periods/<period_id>")
def delete_period(period_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.backup import create_backup_zip

    session = get_session()
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return not_found("対象期間が見つかりません")
    payload = request.get_json(silent=True) or {}
    confirmation = str(payload.get("confirmation", "")).strip()
    expected_confirmation = period.start_date.strftime("%Y-%m")
    if confirmation != expected_confirmation:
        return (
            jsonify(
                {
                    "error": (
                        f"確認用の対象月が一致しません。"
                        f"「{expected_confirmation}」を入力してください"
                    )
                }
            ),
            400,
        )

    summary = {
        "requests": session.scalar(
            select(func.count(ShiftRequest.id)).where(
                ShiftRequest.period_id == period_id
            )
        )
        or 0,
        "versions": session.scalar(
            select(func.count(ScheduleVersion.id)).where(
                ScheduleVersion.period_id == period_id
            )
        )
        or 0,
        "final_versions": session.scalar(
            select(func.count(ScheduleVersion.id)).where(
                ScheduleVersion.period_id == period_id,
                ScheduleVersion.status == VersionStatus.FINAL,
            )
        )
        or 0,
    }
    try:
        backup_path = create_backup_zip(
            reason=f"before-period-delete:{period_id}",
            copy_external=False,
        )
    except Exception as error:
        session.rollback()
        return jsonify({"error": f"削除前バックアップを作成できませんでした: {error}"}), 422

    try:
        session.delete(period)
        session.commit()
    except Exception as error:
        session.rollback()
        return jsonify({"error": f"対象期間を削除できませんでした: {error}"}), 422
    return jsonify(
        {
            "deleted_id": period_id,
            "backup_name": backup_path.name,
            "summary": summary,
        }
    )


@api.put("/periods/<period_id>/employee-settings")
def update_period_employee_settings(period_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    if not session.get(SchedulePeriod, period_id):
        return not_found("対象期間が見つかりません")
    try:
        payloads = [
            PeriodEmployeeSettingPayload.model_validate(item)
            for item in (request.get_json() or [])
        ]
    except ValidationError as error:
        return validation_error(error)
    for payload in payloads:
        setting = session.get(
            PeriodEmployeeSetting,
            (period_id, payload.employee_id),
        )
        if not setting:
            setting = PeriodEmployeeSetting(
                period_id=period_id,
                employee_id=payload.employee_id,
            )
            session.add(setting)
        for key, value in payload.model_dump(exclude={"employee_id"}).items():
            setattr(setting, key, value)
    session.commit()
    return jsonify({"updated": len(payloads)})


@api.put("/periods/<period_id>/defaults")
def update_period_defaults(period_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return not_found("対象期間が見つかりません")
    try:
        payload = PeriodDefaultsPayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    period.default_holiday_target_units = payload.default_holiday_target_units
    settings = session.scalars(
        select(PeriodEmployeeSetting).where(
            PeriodEmployeeSetting.period_id == period_id,
            PeriodEmployeeSetting.holiday_overridden.is_(False),
        )
    ).all()
    for setting in settings:
        setting.holiday_target_units = payload.default_holiday_target_units
    session.commit()
    return jsonify({"updated": len(settings), **period.to_dict()})


@api.get("/staffing-rules")
def list_staffing_rules() -> Response:
    rules = get_session().scalars(
        select(StaffingRule).order_by(StaffingRule.name, StaffingRule.scope)
    ).all()
    return jsonify([item.to_dict() for item in rules])


@api.get("/staffing-group-rules")
def list_staffing_group_rules() -> Response:
    rules = get_session().scalars(
        select(StaffingGroupRule)
        .options(selectinload(StaffingGroupRule.members))
        .order_by(StaffingGroupRule.name, StaffingGroupRule.scope)
    ).all()
    return jsonify([item.to_dict() for item in rules])


@api.post("/staffing-rules")
def create_staffing_rule() -> tuple[Response, int]:
    try:
        payload = StaffingRulePayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    rule = StaffingRule(**payload.model_dump())
    session = get_session()
    session.add(rule)
    session.commit()
    return jsonify(rule.to_dict()), 201


@api.put("/staffing-rules/batch")
def update_staffing_rules_batch() -> Response | tuple[Response, int]:
    from shift_planner.services.master_batch import (
        BatchValidationError,
        apply_staffing_rule_batch,
    )

    try:
        payload = StaffingRuleBatchPayload.model_validate(request.get_json())
        return jsonify(apply_staffing_rule_batch(get_session(), payload))
    except ValidationError as error:
        return batch_schema_validation_response(error)
    except BatchValidationError as error:
        get_session().rollback()
        return batch_validation_response(error)


@api.put("/staffing-group-rules/batch")
def update_staffing_group_rules_batch() -> Response | tuple[Response, int]:
    from shift_planner.services.master_batch import (
        BatchValidationError,
        apply_staffing_group_rule_batch,
    )

    try:
        payload = StaffingGroupRuleBatchPayload.model_validate(request.get_json())
        return jsonify(apply_staffing_group_rule_batch(get_session(), payload))
    except ValidationError as error:
        return batch_schema_validation_response(error)
    except BatchValidationError as error:
        get_session().rollback()
        return batch_validation_response(error)


@api.put("/staffing-rules/<rule_id>")
def update_staffing_rule(rule_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    rule = session.get(StaffingRule, rule_id)
    if not rule:
        return not_found("必要人数ルールが見つかりません")
    try:
        payload = StaffingRulePayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    for key, value in payload.model_dump().items():
        setattr(rule, key, value)
    session.commit()
    return jsonify(rule.to_dict())


@api.put("/periods/<period_id>/requests")
def replace_requests(period_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return not_found("対象期間が見つかりません")
    raw_payload = request.get_json() or []
    if isinstance(raw_payload, dict):
        request_items = raw_payload.get("requests", [])
        external_night_leader_items = raw_payload.get("external_night_leaders")
    else:
        request_items = raw_payload
        external_night_leader_items = None
    if not isinstance(request_items, list) or (
        external_night_leader_items is not None
        and not isinstance(external_night_leader_items, list)
    ):
        return jsonify({"error": "勤務希望の保存形式が正しくありません"}), 400
    try:
        payloads = [
            ShiftRequestPayload.model_validate(item) for item in request_items
        ]
        external_night_leader_payloads = (
            [
                ExternalNightLeaderPayload.model_validate(item)
                for item in external_night_leader_items
            ]
            if external_night_leader_items is not None
            else None
        )
    except ValidationError as error:
        return validation_error(error)
    employees = {
        item.id: item
        for item in session.scalars(select(Employee)).all()
    }
    employee_ids = set(employees)
    requested_shift_ids = {
        payload.shift_type_id
        for payload in payloads
        if payload.request_type == RequestType.SHIFT and payload.shift_type_id
    }
    requested_shifts = {
        item.id: item
        for item in session.scalars(
            select(ShiftType).where(ShiftType.id.in_(requested_shift_ids))
        ).all()
    }
    if len(requested_shifts) != len(requested_shift_ids):
        return jsonify({"error": "存在しない勤務区分が含まれています"}), 400
    part_defaults = {
        (item.employee_id, item.weekday): item
        for item in session.scalars(
            select(EmployeePartWeeklyDefault).where(
                EmployeePartWeeklyDefault.employee_id.in_(employee_ids)
            )
        ).all()
    }
    part_nth_defaults = {
        (item.employee_id, item.nth, item.weekday): item
        for item in session.scalars(
            select(EmployeePartNthWeekdayDefault).where(
                EmployeePartNthWeekdayDefault.employee_id.in_(employee_ids)
            )
        ).all()
    }
    for payload in payloads:
        if not period.start_date <= payload.target_date <= period.end_date:
            return jsonify({"error": "希望日が対象期間外です"}), 400
        if payload.employee_id not in employee_ids:
            return jsonify({"error": "職員が見つかりません"}), 400
        employee = employees[payload.employee_id]
        if not _employee_within_employment_dates(employee, payload.target_date):
            return (
                jsonify(
                    {
                        "error": (
                            f"{employee.name}の{payload.target_date.isoformat()}は"
                            "在籍期間外のため希望入力できません"
                        )
                    }
                ),
                400,
            )
        shift = requested_shifts.get(payload.shift_type_id or "")
        if (
            shift is not None
            and shift.part_time_only
            and employee.employment_type != EmploymentType.PART_TIME
        ):
            return (
                jsonify(
                    {
                        "error": (
                            f"{employee.name}にはパート限定勤務"
                            f"{shift.symbol}を希望入力できません"
                        )
                    }
                ),
                400,
            )
        if shift is not None and not is_request_day_shift_allowed(employee, shift):
            return (
                jsonify(
                    {
                        "error": (
                            f"{employee.name}には正社員希望日勤"
                            f"{shift.symbol}を希望入力できません"
                        )
                    }
                ),
                400,
            )
    for leader_payload in external_night_leader_payloads or []:
        if not period.start_date <= leader_payload.target_date <= period.end_date:
            return jsonify({"error": "外部夜勤リーダーの日付が対象期間外です"}), 400
    session.execute(
        delete(ShiftRequest).where(
            ShiftRequest.period_id == period_id,
            ShiftRequest.employee_id.in_(employee_ids),
        )
    )
    for payload in payloads:
        default = part_nth_defaults.get(
            (
                payload.employee_id,
                ((payload.target_date.day - 1) // 7) + 1,
                payload.target_date.weekday(),
            )
        )
        if default is None:
            default = part_defaults.get((payload.employee_id, payload.target_date.weekday()))
        source = (
            "PART_DEFAULT"
            if default
            and default.request_type == payload.request_type
            and default.shift_type_id == payload.shift_type_id
            else "UI"
        )
        session.add(
            ShiftRequest(
                period_id=period_id,
                source=source,
                **payload.model_dump(),
            )
        )
    holiday_adjustments = adjust_period_holiday_targets_to_fixed_requests(session, period_id)
    paid_leave_adjustments = adjust_period_paid_leave_targets_to_fixed_requests(
        session, period_id
    )
    session.flush()
    ensure_period_employee_settings(session, period_id)
    request_context = load_context(session, period_id)
    _, ban_overrides = requested_shift_constraint_issues(request_context)
    if external_night_leader_payloads is not None:
        session.execute(
            delete(ExternalNightLeader).where(ExternalNightLeader.period_id == period_id)
        )
        for leader_payload in external_night_leader_payloads:
            session.add(
                ExternalNightLeader(period_id=period_id, **leader_payload.model_dump())
            )
    session.commit()
    return jsonify(
        {
            "updated": len(payloads),
            "updated_external_night_leaders": (
                len(external_night_leader_payloads)
                if external_night_leader_payloads is not None
                else None
            ),
            "holiday_adjustments": holiday_adjustments,
            "holiday_adjustment_message": _format_holiday_adjustment_message(
                holiday_adjustments
            ),
            "paid_leave_adjustments": paid_leave_adjustments,
            "paid_leave_adjustment_message": _format_paid_leave_adjustment_message(
                paid_leave_adjustments
            ),
            "ban_overrides": ban_overrides,
            "constraint_issues": ban_overrides,
        }
    )


@api.put("/periods/<period_id>/external-night-leaders")
def replace_external_night_leaders(period_id: str) -> Response | tuple[Response, int]:
    session = get_session()
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return not_found("対象期間が見つかりません")
    try:
        payloads = [
            ExternalNightLeaderPayload.model_validate(item)
            for item in (request.get_json() or [])
        ]
    except ValidationError as error:
        return validation_error(error)
    for leader_payload in payloads:
        if not period.start_date <= leader_payload.target_date <= period.end_date:
            return jsonify({"error": "外部夜勤リーダーの日付が対象期間外です"}), 400
    session.execute(
        delete(ExternalNightLeader).where(ExternalNightLeader.period_id == period_id)
    )
    for leader_payload in payloads:
        session.add(
            ExternalNightLeader(period_id=period_id, **leader_payload.model_dump())
        )
    session.commit()
    return jsonify({"updated": len(payloads)})


@api.get("/part-time-patterns")
def list_part_time_patterns() -> Response:
    patterns = get_session().scalars(
        select(PartTimePattern).order_by(PartTimePattern.employee_id, PartTimePattern.weekday)
    ).all()
    return jsonify(
        [
            {
                "id": item.id,
                "employee_id": item.employee_id,
                "weekday": item.weekday,
                "shift_type_id": item.shift_type_id,
                "replacement_shift_type_id": item.replacement_shift_type_id,
                "active": item.active,
            }
            for item in patterns
        ]
    )


@api.put("/part-time-patterns")
def replace_part_time_patterns() -> Response | tuple[Response, int]:
    session = get_session()
    try:
        payloads = [
            PartTimePatternPayload.model_validate(item) for item in (request.get_json() or [])
        ]
    except ValidationError as error:
        return validation_error(error)
    session.execute(delete(PartTimePattern))
    for payload in payloads:
        session.add(PartTimePattern(**payload.model_dump()))
    session.commit()
    return jsonify({"updated": len(payloads)})


@api.post("/periods/<period_id>/generate")
def generate(period_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.solver import generate_schedule

    try:
        payload = GeneratePayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as error:
        return validation_error(error)
    session = get_session()
    holiday_adjustments = adjust_period_holiday_targets_to_fixed_requests(session, period_id)
    paid_leave_adjustments = adjust_period_paid_leave_targets_to_fixed_requests(
        session, period_id
    )
    session.commit()
    relaxation_map, relaxation_items, precheck = prepare_generation_relaxations(
        session,
        period_id,
        payload,
    )
    if relaxation_map is None:
        return precheck
    if precheck["issues"]:
        return (
            jsonify(
                {
                    "status": "ERROR",
                    "message": "\n".join(
                        str(issue.get("message", "")) for issue in precheck["issues"]
                    ),
                    "precheck_issues": precheck["issues"],
                    "warnings": precheck["warnings"],
                    "constraint_issues": precheck["constraint_issues"],
                    "ban_overrides": precheck["ban_overrides"],
                    "suggestions": precheck["suggestions"],
                    "holiday_adjustments": holiday_adjustments,
                    "holiday_adjustment_message": _format_holiday_adjustment_message(
                        holiday_adjustments
                    ),
                    "paid_leave_adjustments": paid_leave_adjustments,
                    "paid_leave_adjustment_message": _format_paid_leave_adjustment_message(
                        paid_leave_adjustments
                    ),
                }
            ),
            422,
        )

    result = generate_schedule(
        period_id,
        time_limit_seconds=current_app.config["APP_CONFIG"].solver_time_limit_seconds,
        solver_worker_count=current_app.config["APP_CONFIG"].solver_worker_count,
        staffing_group_relaxations=relaxation_map,
        relaxations=relaxation_items,
        reason="自動生成（勤務グループ一時緩和）" if relaxation_items else "自動生成",
    )
    if relaxation_items:
        result["staffing_group_relaxations"] = relaxation_items
    result["holiday_adjustments"] = holiday_adjustments
    result["holiday_adjustment_message"] = _format_holiday_adjustment_message(
        holiday_adjustments
    )
    result["paid_leave_adjustments"] = paid_leave_adjustments
    result["paid_leave_adjustment_message"] = _format_paid_leave_adjustment_message(
        paid_leave_adjustments
    )
    result["warnings"] = [*precheck["warnings"], *result.get("warnings", [])]
    result["ban_overrides"] = precheck["ban_overrides"]
    result["constraint_issues"] = [
        *precheck["constraint_issues"],
        *result.get("constraint_issues", []),
    ]
    if not result.get("version") and not result.get("message"):
        errors = result.get("errors")
        result["message"] = (
            "\n".join(str(item) for item in errors)
            if isinstance(errors, list) and errors
            else "条件を満たす勤務表を生成できませんでした。生成不能診断を実行してください。"
        )
    status = 201 if result.get("version") else 422
    return jsonify(result), status


@api.post("/periods/<period_id>/generate-jobs")
def start_generate_job(period_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.generation_jobs import start_generation_job

    try:
        payload = GeneratePayload.model_validate(request.get_json(silent=True) or {})
    except ValidationError as error:
        return validation_error(error)
    session = get_session()
    relaxation_map, relaxation_items, precheck = prepare_generation_relaxations(
        session,
        period_id,
        payload,
    )
    if relaxation_map is None:
        return precheck
    session.commit()
    job = start_generation_job(
        current_app._get_current_object(),
        period_id,
        max_seconds=current_app.config["APP_CONFIG"].solver_time_limit_seconds,
        staffing_group_relaxations=relaxation_map,
        staffing_group_relaxation_items=relaxation_items,
    )
    status_code = 200 if job.existing else 202
    return jsonify(job.to_dict()), status_code


@api.get("/generation-jobs/<job_id>")
def get_generate_job(job_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.generation_jobs import get_generation_job

    job = get_generation_job(job_id)
    if not job:
        return jsonify({"error": "生成状態を再取得できません。再実行してください。"}), 404
    return jsonify(job.to_dict())


@api.post("/generation-jobs/<job_id>/<action>")
def generation_action(job_id, action):
    from shift_planner.services.generation_jobs import get_generation_job, adopt_improvement
    job = get_generation_job(job_id)
    if not job or action not in {"stop", "adopt"}:
        return not_found("生成ジョブがありません")
    if action == "stop":
        job.control.stop()
        return jsonify(stopped=True)
    try:
        body = request.get_json(silent=True) or {}
        return jsonify(version=adopt_improvement(job, body.get("version_id")))
    except (ValueError, RuntimeError) as error:
        get_session().rollback()
        return jsonify(error=str(error)), 409


@api.post("/periods/<period_id>/diagnostic-jobs")
def start_diagnostic_job(period_id):
    from shift_planner.services.diagnostic_jobs import start
    return jsonify(job_id=start(current_app._get_current_object(), period_id)), 202


@api.route("/diagnostic-jobs/<job_id>", methods=["GET", "DELETE"])
def diagnostic_job(job_id):
    from shift_planner.services.diagnostic_jobs import read
    result = read(job_id, request.method == "DELETE")
    if result is None:
        return not_found("診断結果がありません。再診断してください。")
    return jsonify(result)


@api.post("/periods/<period_id>/diagnose")
def diagnose(period_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.diagnostics import diagnose_infeasible

    session = get_session()
    # Preview generation's target adjustments without persisting diagnostic work.
    preview = session.begin_nested()
    try:
        holiday_adjustments = adjust_period_holiday_targets_to_fixed_requests(session, period_id)
        paid_leave_adjustments = adjust_period_paid_leave_targets_to_fixed_requests(
            session, period_id
        )
        session.flush()
        from shift_planner.services.search_control import active_search
        snapshot = None
        limit = current_app.config["APP_CONFIG"].diagnostic_time_limit_seconds
        if active_search.get():
            try:
                ensure_period_employee_settings(session, period_id)
                snapshot = load_context(session, period_id)
                for previous in snapshot.previous_assignments.values():
                    _ = previous.shift_type
                session.expunge_all()
            except SchedulingInputError:
                pass
        if snapshot is None:
            result = diagnose_infeasible(period_id, time_limit_seconds=limit)
    finally:
        preview.rollback()
    if snapshot is not None:
        result = diagnose_infeasible(period_id, time_limit_seconds=limit, snapshot=snapshot)
    result["adjustments_preview_only"] = True
    result["holiday_adjustments"] = holiday_adjustments
    result["holiday_adjustment_message"] = _format_holiday_adjustment_message(
        holiday_adjustments
    ).replace("補正しました。", "補正して試算しました（設定は変更していません）。")
    result["paid_leave_adjustments"] = paid_leave_adjustments
    result["paid_leave_adjustment_message"] = _format_paid_leave_adjustment_message(
        paid_leave_adjustments
    ).replace("補正しました。", "補正して試算しました（設定は変更していません）。")
    return jsonify(result)


@api.get("/versions/<version_id>")
def get_version(version_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.validator import validate_version

    session = get_session()
    version = session.scalar(
        select(ScheduleVersion)
        .where(ScheduleVersion.id == version_id)
        .options(
            selectinload(ScheduleVersion.assignments),
            selectinload(ScheduleVersion.warnings),
        )
    )
    if not version:
        return not_found("シフト版が見つかりません")
    return jsonify(
        {
            **version.to_dict(),
            "assignments": _assignments_with_parent_changes(session, version),
            "warnings": [item.to_dict() for item in version.warnings],
            "current_rule_errors": validate_version(version_id),
        }
    )


@api.delete("/versions/<version_id>")
def delete_version(version_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.backup import create_backup_zip

    session = get_session()
    version = session.scalar(
        select(ScheduleVersion)
        .where(ScheduleVersion.id == version_id)
        .options(
            selectinload(ScheduleVersion.assignments),
            selectinload(ScheduleVersion.warnings),
        )
    )
    if not version:
        return not_found("シフト版が見つかりません")
    if version.status != VersionStatus.DRAFT:
        return jsonify({"error": "確定済みまたはアーカイブ済みの版は削除できません"}), 422
    period_id = version.period_id
    try:
        backup_path = create_backup_zip(
            reason=f"before-version-delete:{version_id}",
            copy_external=False,
        )
    except Exception as error:
        session.rollback()
        return jsonify({"error": f"削除前バックアップを作成できませんでした: {error}"}), 422

    try:
        session.delete(version)
        session.commit()
    except Exception as error:
        session.rollback()
        return jsonify({"error": f"シフト版を削除できませんでした: {error}"}), 422
    return jsonify(
        {
            "deleted_id": version_id,
            "period_id": period_id,
            "backup_name": backup_path.name,
        }
    )


@api.post("/versions/<version_id>/finalize")
def finalize_version(version_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.validator import validate_version

    session = get_session()
    version = session.get(ScheduleVersion, version_id)
    if not version:
        return not_found("シフト版が見つかりません")
    errors = validate_version(version_id)
    if errors:
        return jsonify({"error": "ハード制約違反が残っているため確定できません", "details": errors}), 422
    session.execute(
        ScheduleVersion.__table__.update()
        .where(
            ScheduleVersion.period_id == version.period_id,
            ScheduleVersion.status == VersionStatus.FINAL,
        )
        .values(status=VersionStatus.ARCHIVED)
    )
    version.status = VersionStatus.FINAL
    session.commit()
    return jsonify(version.to_dict())


@api.post("/versions/<version_id>/edit")
def edit_version(version_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.versions import create_edited_version

    try:
        payload = EditVersionPayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    result = create_edited_version(version_id, payload)
    if "error" in result:
        return jsonify(result), 422
    return jsonify(result), 201


@api.post("/versions/<version_id>/absence")
def record_absence(version_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.versions import create_absence_version

    try:
        payload = AbsencePayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    result = create_absence_version(
        version_id,
        payload,
        time_limit_seconds=current_app.config["APP_CONFIG"].solver_time_limit_seconds,
    )
    if "error" in result:
        return jsonify(result), 422
    return jsonify(result), 201


@api.post("/versions/<version_id>/local-regenerate")
def local_regenerate(version_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.versions import create_local_regeneration

    try:
        payload = LocalRegeneratePayload.model_validate(request.get_json())
    except ValidationError as error:
        return validation_error(error)
    result = create_local_regeneration(version_id, payload)
    if "error" in result:
        return jsonify(result), 422
    return jsonify(result), 201


@api.get("/excel/master-template")
def download_master_template() -> Response:
    from shift_planner.services.excel import build_master_template

    path = build_master_template()
    return send_file(path, as_attachment=True, download_name="shift-master-template.xlsx")


@api.post("/excel/master-import")
def import_master() -> Response | tuple[Response, int]:
    from shift_planner.services.excel import import_master_workbook

    uploaded = request.files.get("file")
    if not uploaded:
        return jsonify({"error": "Excelファイルを選択してください"}), 400
    result = import_master_workbook(uploaded.stream)
    return jsonify(result), 200 if result.get("success") else 422


@api.get("/periods/<period_id>/excel/request-template")
def download_request_template(period_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.excel import build_request_template

    path = build_request_template(period_id)
    if not path:
        return not_found("対象期間が見つかりません")
    return send_file(path, as_attachment=True, download_name=path.name)


@api.post("/periods/<period_id>/excel/request-import")
def import_requests(period_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.excel import import_request_workbook

    uploaded = request.files.get("file")
    if not uploaded:
        return jsonify({"error": "Excelファイルを選択してください"}), 400
    result = import_request_workbook(period_id, uploaded.stream)
    return jsonify(result), 200 if result.get("success") else 422


@api.get("/versions/<version_id>/excel")
def export_version_excel(version_id: str) -> Response | tuple[Response, int]:
    from shift_planner.services.excel import build_schedule_workbook

    path = build_schedule_workbook(version_id)
    if not path:
        return not_found("シフト版が見つかりません")
    return send_file(path, as_attachment=True, download_name=path.name)


@api.post("/backup")
def create_backup() -> Response:
    from shift_planner.services.backup import create_backup_zip

    path = create_backup_zip(reason="manual")
    return jsonify({"path": str(path)})


@api.get("/initial-settings/status")
def get_initial_settings_status() -> Response | tuple[Response, int]:
    from shift_planner.services.initial_settings import initial_settings_status

    try:
        return jsonify(initial_settings_status())
    except Exception as error:
        return jsonify({"available": False, "exists": True, "valid": False, "error": str(error)}), 422


@api.post("/settings/restore-initial")
def restore_initial_settings_api() -> Response | tuple[Response, int]:
    from shift_planner.services.initial_settings import restore_initial_settings

    try:
        result = restore_initial_settings()
    except Exception as error:
        get_session().rollback()
        return jsonify({"success": False, "error": str(error)}), 422
    return jsonify(result), 200 if result.get("success") else 422


@api.post("/restore")
def restore_backup() -> Response | tuple[Response, int]:
    from shift_planner.services.backup import restore_backup_zip

    payload = request.get_json() or {}
    name = str(payload.get("name", ""))
    config = current_app.config["APP_CONFIG"]
    path = (config.backup_dir / name).resolve()
    if path.parent != config.backup_dir.resolve() or not path.exists():
        return not_found("バックアップが見つかりません")
    try:
        return jsonify(restore_backup_zip(path))
    except Exception as error:
        return jsonify({"error": str(error)}), 422


@api.get("/backups")
def list_backups() -> Response:
    config = current_app.config["APP_CONFIG"]
    backups = sorted(config.backup_dir.glob("*.zip"), reverse=True)
    return jsonify(
        [{"name": item.name, "size": item.stat().st_size} for item in backups[:100]]
    )


@api.get("/sync/settings")
def get_sync_settings() -> Response:
    from shift_planner.services.sync_settings import sync_settings_payload

    return jsonify(sync_settings_payload())


@api.post("/sync/select-folder")
def select_sync_folder() -> Response | tuple[Response, int]:
    from shift_planner.services.sync_settings import select_nas_root_folder

    try:
        return jsonify(select_nas_root_folder())
    except Exception as error:
        return jsonify({"error": str(error)}), 422


@api.put("/sync/settings")
def update_sync_settings() -> Response | tuple[Response, int]:
    from shift_planner.services.sync_settings import save_sync_settings

    payload = request.get_json() or {}
    try:
        return jsonify(save_sync_settings(str(payload.get("nas_root", ""))))
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    except Exception as error:
        return jsonify({"error": str(error)}), 422


@api.post("/sync/acquire")
def acquire_sync_lock() -> Response | tuple[Response, int]:
    from shift_planner.services.nas_sync import acquire_workspace

    result = acquire_workspace()
    return jsonify(result), 200 if result.get("success") else 409


@api.post("/sync/pull")
def pull_sync() -> Response | tuple[Response, int]:
    from shift_planner.services.nas_sync import pull_workspace

    result = pull_workspace()
    return jsonify(result), 200 if result.get("success") else 409


@api.get("/sync/status")
def get_sync_status() -> Response:
    from shift_planner.services.auto_sync import get_auto_sync_status

    return jsonify(get_auto_sync_status(current_app))


@api.post("/sync/push")
def push_sync() -> Response | tuple[Response, int]:
    from shift_planner.services.auto_sync import run_sync_now

    payload = request.get_json(silent=True) or {}
    result = run_sync_now(current_app, force=bool(payload.get("force")))
    return jsonify(result), 200 if result.get("success") else 409


@api.post("/sync/release")
def release_sync_lock() -> Response | tuple[Response, int]:
    from shift_planner.services.nas_sync import release_workspace

    result = release_workspace()
    return jsonify(result), 200 if result.get("success") else 409


@api.post("/sync/force-unlock")
def force_sync_unlock() -> Response | tuple[Response, int]:
    from shift_planner.services.nas_sync import force_unlock

    result = force_unlock()
    return jsonify(result), 200 if result.get("success") else 409


@api.post("/sync/resolve-conflict")
def resolve_sync_conflict() -> Response | tuple[Response, int]:
    from pathlib import Path

    from shift_planner.services.nas_sync import resolve_conflict

    payload = request.get_json() or {}
    choice = str(payload.get("choice", ""))
    conflict_dir = Path(str(payload.get("conflict_dir", ""))).resolve()
    config = current_app.config["APP_CONFIG"]
    allowed_root = (
        (config.nas_root / "ShiftPlannerData" / "conflicts").resolve()
        if config.nas_root
        else None
    )
    if not allowed_root or allowed_root not in conflict_dir.parents:
        return jsonify({"error": "競合ディレクトリが不正です"}), 400
    result = resolve_conflict(choice, conflict_dir)
    return jsonify(result), 200 if result.get("success") else 409


@api.post("/update/stage")
def stage_update() -> Response | tuple[Response, int]:
    from shift_planner.services.updater import stage_update as stage

    try:
        result = stage()
    except Exception as error:
        return jsonify({"success": False, "error": str(error)}), 422
    return jsonify(result), 200 if result.get("success") else 422


@api.get("/stats")
def stats() -> Response:
    session = get_session()
    return jsonify(
        {
            "employees": session.scalar(select(func.count(Employee.id))) or 0,
            "periods": session.scalar(select(func.count(SchedulePeriod.id))) or 0,
            "versions": session.scalar(select(func.count(ScheduleVersion.id))) or 0,
            "days_in_current_month": calendar.monthrange(date.today().year, date.today().month)[
                1
            ],
        }
    )
