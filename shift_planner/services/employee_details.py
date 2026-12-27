from collections.abc import Callable

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from shift_planner.domain import ShiftCategory
from shift_planner.models import (
    EmployeePartNthWeekdayDefault,
    EmployeePartWeeklyDefault,
    EmployeeShiftAllowList,
    EmployeeShiftBan,
    EmployeeShiftCategoryBan,
    EmployeeShiftCategorySequenceBan,
    EmployeeShiftSequenceBan,
    EmployeeWeekdayShiftBan,
    EmployeeWeekdayShiftCategoryBan,
    ShiftType,
)
from shift_planner.schemas import EmployeeRestrictionPayload, PartWeeklyDefaultsPayload

Writer = Callable[[str], None]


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


def prepare_restrictions(session: Session, payload: EmployeeRestrictionPayload) -> Writer:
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
        raise ValueError("、".join(errors))

    def write(employee_id: str) -> None:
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

    return write


def prepare_defaults(session: Session, payload: PartWeeklyDefaultsPayload) -> Writer:
    weekly_keys = {item.weekday for item in payload.items}
    nth_keys = {(item.nth, item.weekday) for item in payload.nth_items}
    if len(weekly_keys) != len(payload.items) or len(nth_keys) != len(payload.nth_items):
        raise ValueError("曜日既定が重複しています")
    shifts_by_id = {item.id: item for item in session.scalars(select(ShiftType)).all()}
    shift_ids = set(shifts_by_id)
    for item in [*payload.items, *payload.nth_items]:
        if item.shift_type_id and item.shift_type_id not in shift_ids:
            raise ValueError("曜日既定の勤務区分が見つかりません")

    def write(employee_id: str) -> None:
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

    return write
