from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from shift_planner.domain import PeriodStatus, RuleScope
from shift_planner.models import (
    StaffingException,
    Assignment,
    Employee,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ShiftType,
    StaffingGroupRule,
    StaffingGroupRuleMember,
    StaffingRule,
    new_id,
)
from shift_planner.schemas import (
    EmployeeBatchPayload,
    StaffingGroupRuleBatchPayload,
    ShiftTypeBatchPayload,
    StaffingRuleBatchPayload,
)
from shift_planner.services.employee_details import Writer, prepare_defaults, prepare_restrictions
from shift_planner.services.employees import sync_night_capabilities
from shift_planner.services.period_settings import ensure_period_employee_settings


class BatchValidationError(ValueError):
    def __init__(self, details: list[dict[str, str | int | None]]):
        super().__init__("バッチ更新の検証に失敗しました")
        self.details = details


def _detail(
    *,
    row: int,
    target_id: str | None,
    field: str,
    message: str,
) -> dict[str, str | int | None]:
    return {
        "row": row,
        "target_id": target_id,
        "field": field,
        "cell": f"{row}:{field}",
        "message": message,
    }


def _duplicates(values: Iterable[str]) -> set[str]:
    seen: set[str] = set()
    duplicate: set[str] = set()
    for value in values:
        if value in seen:
            duplicate.add(value)
        seen.add(value)
    return duplicate


def _active_periods(session: Session) -> list[SchedulePeriod]:
    return session.scalars(
        select(SchedulePeriod).where(
            SchedulePeriod.status.in_([PeriodStatus.DRAFT, PeriodStatus.ACTIVE])
        )
    ).all()


def apply_employee_batch(
    session: Session, payload: EmployeeBatchPayload, *, commit: bool = True
) -> dict[str, Any]:
    details: list[dict[str, str | int | None]] = []
    existing = {item.id: item for item in session.scalars(select(Employee)).all()}
    delete_ids = set(payload.delete_ids)
    if len(delete_ids) != len(payload.delete_ids):
        details.append(
            _detail(row=0, target_id=None, field="delete_ids", message="削除IDが重複しています")
        )
    for employee_id in sorted(delete_ids - set(existing)):
        details.append(
            _detail(row=0, target_id=employee_id, field="delete_ids", message="職員が見つかりません")
        )

    item_ids = [item.id for item in payload.items if item.id]
    for employee_id in _duplicates(item_ids):
        details.append(
            _detail(row=0, target_id=employee_id, field="id", message="同じ職員が重複しています")
        )
    for row, item in enumerate(payload.items, start=1):
        if item.id and item.id not in existing:
            details.append(
                _detail(row=row, target_id=item.id, field="id", message="職員が見つかりません")
            )
        if item.id and item.id in delete_ids:
            details.append(
                _detail(
                    row=row,
                    target_id=item.id,
                    field="id",
                    message="更新と削除を同時には指定できません",
                )
            )

    assigned_delete_ids = set(
        session.scalars(
            select(Assignment.employee_id)
            .where(Assignment.employee_id.in_(delete_ids))
            .distinct()
        ).all()
    )
    for employee_id in sorted(assigned_delete_ids):
        details.append(
            _detail(
                row=0,
                target_id=employee_id,
                field="delete_ids",
                message="生成済みシフトに含まれる職員は削除できません。生成対象外にしてください",
            )
        )

    reserved_codes = {employee.code for employee in existing.values()}
    next_number = max(
        (
            int(code[1:])
            for code in reserved_codes
            if code and code.startswith("E") and code[1:].isdigit()
        ),
        default=0,
    )
    prepared: list[tuple[Any, dict[str, Any], list[Writer]]] = []
    client_ids: set[str] = set()
    for row, item in enumerate(payload.items, start=1):
        if item.id and item.id not in existing:
            continue
        data = item.model_dump(exclude={"id", "client_id", "restrictions", "defaults"})
        writers: list[Writer] = []
        field = "client_id"
        try:
            if item.client_id:
                if item.client_id in client_ids:
                    raise ValueError("職員の仮IDが重複しています")
                client_ids.add(item.client_id)
            if item.restrictions is not None:
                field = "restrictions"
                writers.append(prepare_restrictions(session, item.restrictions))
            if item.defaults is not None:
                field = "defaults"
                writers.append(prepare_defaults(session, item.defaults))
        except ValueError as error:
            details.append(_detail(
                row=row, target_id=item.id or item.client_id, field=field, message=str(error)
            ))
        if item.id:
            data["code"] = existing[item.id].code
        else:
            while True:
                next_number += 1
                candidate = f"E{next_number:04d}"
                if candidate not in reserved_codes:
                    data["code"] = candidate
                    reserved_codes.add(candidate)
                    break
        reserved_codes.discard(str(data["code"]))
        code = str(data["code"])
        if code in reserved_codes:
            details.append(
                _detail(
                    row=row,
                    target_id=item.id or item.client_id,
                    field="code",
                    message="職員コードが重複しています",
                )
            )
        reserved_codes.add(code)
        prepared.append((item, data, writers))

    if details:
        raise BatchValidationError(details)

    created: list[dict[str, str]] = []
    next_order = (session.scalar(select(func.max(Employee.display_order))) or 0) + 10
    periods = _active_periods(session)
    for item, data, writers in prepared:
        employee = existing.get(item.id) if item.id else None
        if employee:
            for key, value in data.items():
                if key == "display_order" and value is None:
                    continue
                setattr(employee, key, value)
        else:
            if data["display_order"] is None:
                data["display_order"] = next_order
                next_order += 10
            employee = Employee(**data)
            session.add(employee)
            session.flush()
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
            created.append({"client_id": item.client_id or "", "id": employee.id, "code": employee.code})
        sync_night_capabilities(session, employee)
        for write in writers:
            write(employee.id)

    for employee_id in delete_ids:
        session.delete(existing[employee_id])
    # Autoflush is disabled. Include pending settings in the missing-row check.
    session.flush()
    for period in periods:
        ensure_period_employee_settings(session, period.id)
    if commit:
        session.commit()
    else:
        session.flush()
    employees = session.scalars(
        select(Employee).order_by(Employee.display_order, Employee.code)
    ).all()
    return {"items": [item.to_dict() for item in employees], "created": created}


def apply_shift_type_batch(session: Session, payload: ShiftTypeBatchPayload) -> dict[str, Any]:
    details: list[dict[str, str | int | None]] = []
    existing = {item.id: item for item in session.scalars(select(ShiftType)).all()}
    item_ids = [item.id for item in payload.items if item.id]
    for shift_id in _duplicates(item_ids):
        details.append(
            _detail(row=0, target_id=shift_id, field="id", message="同じ勤務区分が重複しています")
        )

    id_map: dict[str, str] = {}
    assigned_ids: list[str] = []
    for row, item in enumerate(payload.items, start=1):
        if item.id and item.id not in existing:
            details.append(
                _detail(row=row, target_id=item.id, field="id", message="勤務区分が見つかりません")
            )
        assigned_id = item.id or new_id()
        assigned_ids.append(assigned_id)
        if item.client_id:
            if item.client_id in id_map:
                details.append(
                    _detail(
                        row=row,
                        target_id=item.client_id,
                        field="client_id",
                        message="client_idが重複しています",
                    )
                )
            id_map[item.client_id] = assigned_id

    resulting_ids = set(existing) | set(assigned_ids)
    reserved_codes = {
        shift.code for shift_id, shift in existing.items() if shift_id not in item_ids
    }
    prepared: list[tuple[Any, str, dict[str, Any]]] = []
    reference_fields = ("staffing_credit_shift_id", "successor_day1_id", "successor_day2_id")
    for row, (item, assigned_id) in enumerate(
        zip(payload.items, assigned_ids, strict=True), start=1
    ):
        data = item.model_dump(exclude={"id", "client_id"})
        if data["code"] in reserved_codes:
            details.append(
                _detail(
                    row=row,
                    target_id=item.id or item.client_id,
                    field="code",
                    message="勤務コードが重複しています",
                )
            )
        reserved_codes.add(data["code"])
        for field in reference_fields:
            reference = data[field]
            if reference in id_map:
                data[field] = id_map[reference]
            if data[field] and data[field] not in resulting_ids:
                details.append(
                    _detail(
                        row=row,
                        target_id=item.id or item.client_id,
                        field=field,
                        message="参照先の勤務区分が見つかりません",
                    )
                )
            if data[field] == assigned_id:
                details.append(
                    _detail(
                        row=row,
                        target_id=item.id or item.client_id,
                        field=field,
                        message="自分自身は参照できません",
                    )
                )
        prepared.append((item, assigned_id, data))

    if details:
        raise BatchValidationError(details)

    created: list[dict[str, str]] = []
    for item, assigned_id, data in prepared:
        shift = existing.get(item.id) if item.id else None
        if shift:
            for key, value in data.items():
                setattr(shift, key, value)
        else:
            shift = ShiftType(id=assigned_id, **data)
            session.add(shift)
            created.append({"client_id": item.client_id or "", "id": shift.id})
    session.commit()
    shifts = session.scalars(
        select(ShiftType).order_by(ShiftType.display_order, ShiftType.code)
    ).all()
    return {"items": [item.to_dict() for item in shifts], "created": created}


def _staffing_key(item: Any) -> tuple[str, RuleScope, int | None, Any]:
    return (
        item.shift_type_id,
        item.scope,
        item.weekday if item.scope == RuleScope.WEEKDAY else None,
        item.target_date if item.scope == RuleScope.DATE else None,
    )


def apply_staffing_rule_batch(
    session: Session, payload: StaffingRuleBatchPayload
) -> dict[str, Any]:
    details: list[dict[str, str | int | None]] = []
    existing = {item.id: item for item in session.scalars(select(StaffingRule)).all()}
    shift_ids = set(session.scalars(select(ShiftType.id)).all())
    item_ids = [item.id for item in payload.items if item.id]
    for rule_id in _duplicates(item_ids):
        details.append(
            _detail(row=0, target_id=rule_id, field="id", message="同じ人数ルールが重複しています")
        )

    active_keys: dict[tuple[str, RuleScope, int | None, Any], int] = {}
    for rule_id, rule in existing.items():
        if rule_id not in item_ids and rule.active:
            active_keys[_staffing_key(rule)] = 0
    for row, item in enumerate(payload.items, start=1):
        if item.id and item.id not in existing:
            details.append(
                _detail(row=row, target_id=item.id, field="id", message="人数ルールが見つかりません")
            )
        if item.shift_type_id not in shift_ids:
            details.append(
                _detail(
                    row=row,
                    target_id=item.id or item.client_id,
                    field="shift_type_id",
                    message="勤務区分が見つかりません",
                )
            )
        if item.active:
            key = _staffing_key(item)
            if key in active_keys:
                source = active_keys[key]
                details.append(
                    _detail(
                        row=row,
                        target_id=item.id or item.client_id,
                        field="scope",
                        message=(
                            f"{source}行目と同じ優先度のルールです"
                            if source
                            else "既存ルールと同じ優先度です"
                        ),
                    )
                )
            else:
                active_keys[key] = row

    if details:
        raise BatchValidationError(details)

    created: list[dict[str, str]] = []
    for item in payload.items:
        data = item.model_dump(exclude={"id", "client_id"})
        rule = existing.get(item.id) if item.id else None
        if rule:
            for key, value in data.items():
                setattr(rule, key, value)
        else:
            rule = StaffingRule(**data)
            session.add(rule)
            session.flush()
            created.append({"client_id": item.client_id or "", "id": rule.id})
    session.commit()
    rules = session.scalars(
        select(StaffingRule).order_by(StaffingRule.name, StaffingRule.scope)
    ).all()
    return {"items": [item.to_dict() for item in rules], "created": created}


def _group_scope_key(item: Any) -> tuple[RuleScope, int | None, Any]:
    return (
        item.scope,
        item.weekday if item.scope == RuleScope.WEEKDAY else None,
        item.target_date if item.scope == RuleScope.DATE else None,
    )


def _staffing_group_key(item: Any, members: list[str]) -> tuple[tuple[str, ...], RuleScope, int | None, Any]:
    return (
        tuple(sorted(members)),
        *_group_scope_key(item),
    )


def apply_staffing_group_rule_batch(
    session: Session, payload: StaffingGroupRuleBatchPayload
) -> dict[str, Any]:
    details: list[dict[str, str | int | None]] = []
    existing = {
        item.id: item
        for item in session.scalars(
            select(StaffingGroupRule).options(selectinload(StaffingGroupRule.members))
        ).all()
    }
    shift_ids = set(session.scalars(select(ShiftType.id)).all())
    item_ids = [item.id for item in payload.items if item.id and not item.deleted]
    delete_ids = set(payload.delete_ids) | {
        item.id for item in payload.items if item.id and item.deleted
    }

    for rule_id in _duplicates(item_ids):
        details.append(
            _detail(row=0, target_id=rule_id, field="id", message="勤務グループIDが重複しています")
        )
    for rule_id in delete_ids:
        dates = session.scalars(
            select(StaffingException.target_date)
            .where(StaffingException.group_rule_id == rule_id)
            .order_by(StaffingException.target_date)
        ).all()
        if dates:
            details.append(_detail(
                row=0, target_id=rule_id, field="delete_ids",
                message="日付別例外設定で使用中です。先に例外を削除してください: "
                + "、".join(day.isoformat() for day in dates),
            ))
        if rule_id not in existing:
            details.append(
                _detail(row=0, target_id=rule_id, field="delete_ids", message="削除対象の勤務グループが見つかりません")
            )
    for rule_id in set(item_ids) & delete_ids:
        details.append(
            _detail(row=0, target_id=rule_id, field="id", message="同じ勤務グループを更新と削除に同時指定しています")
        )

    active_keys: dict[tuple[tuple[str, ...], RuleScope, int | None, Any], int] = {}
    for rule_id, rule in existing.items():
        if rule_id in delete_ids or rule_id in item_ids or not rule.active:
            continue
        active_keys[
            _staffing_group_key(rule, [member.shift_type_id for member in rule.members])
        ] = 0

    for row, item in enumerate(payload.items, start=1):
        if item.deleted:
            continue
        if item.id and item.id not in existing:
            details.append(
                _detail(row=row, target_id=item.id, field="id", message="勤務グループが見つかりません")
            )
        missing_shift_ids = [
            shift_id for shift_id in item.member_shift_type_ids if shift_id not in shift_ids
        ]
        if missing_shift_ids:
            details.append(
                _detail(
                    row=row,
                    target_id=item.id or item.client_id,
                    field="member_shift_type_ids",
                    message=f"対象勤務が見つかりません: {', '.join(missing_shift_ids)}",
                )
            )
        if item.active:
            key = _staffing_group_key(item, item.member_shift_type_ids)
            if key in active_keys:
                source = active_keys[key]
                details.append(
                    _detail(
                        row=row,
                        target_id=item.id or item.client_id,
                        field="scope",
                        message=(
                            f"{source}行目と同じ対象勤務・適用条件の勤務グループです"
                            if source
                            else "既存の勤務グループと同じ対象勤務・適用条件です"
                        ),
                    )
                )
            else:
                active_keys[key] = row

    if details:
        raise BatchValidationError(details)

    created: list[dict[str, str]] = []
    for rule_id in delete_ids:
        rule = existing.get(rule_id)
        if rule:
            session.delete(rule)

    for item in payload.items:
        if item.deleted:
            continue
        data = item.model_dump(
            exclude={"id", "client_id", "member_shift_type_ids", "deleted"}
        )
        rule = existing.get(item.id) if item.id else None
        if rule:
            # Clients predating floor selection omit the field when editing other settings.
            if "allowed_floors" not in item.model_fields_set:
                data["allowed_floors"] = {
                    sid: floors for sid, floors in rule.allowed_floors.items()
                    if sid in item.member_shift_type_ids
                }
            for key, value in data.items():
                setattr(rule, key, value)
            rule.members = [
                StaffingGroupRuleMember(shift_type_id=shift_id)
                for shift_id in item.member_shift_type_ids
            ]
        else:
            rule = StaffingGroupRule(**data)
            rule.members = [
                StaffingGroupRuleMember(shift_type_id=shift_id)
                for shift_id in item.member_shift_type_ids
            ]
            session.add(rule)
            session.flush()
            created.append({"client_id": item.client_id or "", "id": rule.id})

    session.commit()
    rules = session.scalars(
        select(StaffingGroupRule)
        .options(selectinload(StaffingGroupRule.members))
        .order_by(StaffingGroupRule.name, StaffingGroupRule.scope)
    ).all()
    return {"items": [item.to_dict() for item in rules], "created": created}
