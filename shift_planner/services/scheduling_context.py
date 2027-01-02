from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from shift_planner.domain import (
    EmploymentType,
    Floor,
    RequestType,
    RuleScope,
    ShiftCategory,
    VersionStatus,
)
from shift_planner.models import (
    Assignment,
    Employee,
    EmployeePartNthWeekdayDefault,
    EmployeePartWeeklyDefault,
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
    StaffingException,
    StaffingGroupRule,
    StaffingRule,
)


class SchedulingInputError(ValueError):
    condition_snapshot: dict[str, Any] | None = None

    def __init__(self, messages: list[str]):
        super().__init__("; ".join(messages))
        self.messages = messages


@dataclass(slots=True)
class SchedulingContext:
    period: SchedulePeriod
    dates: list[date]
    employees: list[Employee]
    shifts: list[ShiftType]
    settings: dict[str, PeriodEmployeeSetting]
    shift_bans: set[tuple[str, str]]
    shift_allow_lists: set[tuple[str, str]]
    shift_allow_lists_by_employee: dict[str, set[str]]
    category_bans: set[tuple[str, ShiftCategory]]
    sequence_bans: set[tuple[str, str, str]]
    category_sequence_bans: set[
        tuple[str, str | None, ShiftCategory | None, str | None, ShiftCategory | None]
    ]
    weekday_bans: set[tuple[str, int, int, str]]
    weekday_category_bans: set[tuple[str, int, int, ShiftCategory]]
    requests: dict[tuple[str, date], ShiftRequest]
    staffing: dict[tuple[date, str], int]
    staffing_groups: list["StaffingGroupConstraint"]
    part_patterns: dict[tuple[str, int], "PartPatternConstraint"]
    part_weekly_defaults: dict[tuple[str, int], EmployeePartWeeklyDefault]
    part_nth_weekday_defaults: dict[tuple[str, int, int], EmployeePartNthWeekdayDefault]
    part_default_suppressions: set[tuple[str, date]]
    external_leaders: set[date]
    previous_assignments: dict[tuple[str, date], Assignment]
    has_previous_final_version: bool
    fixed_assignments: dict[tuple[str, date], str]
    manual_fixed_assignments: set[tuple[str, date]]
    holiday_target_overrides: dict[str, int]
    input_fingerprint: str
    condition_snapshot: dict[str, Any] | None = None
    # Diagnostic probes can suppress only the derived ③/④ absence replacement
    # without changing the underlying requests or employee defaults.
    part_replacement_exclusions: set[tuple[str, date]] = field(default_factory=set)
    staffing_exceptions: dict[tuple[date, str], int | None] = field(default_factory=dict)
    group_floors: dict[tuple[date, str], set[str]] = field(default_factory=dict)

    @property
    def shifts_by_id(self) -> dict[str, ShiftType]:
        return {item.id: item for item in self.shifts}

    @property
    def shifts_by_code(self) -> dict[str, ShiftType]:
        return {item.code: item for item in self.shifts}


def start_post_night_requests(context: SchedulingContext) -> dict[tuple[str, date], str]:
    start_date = context.period.start_date
    shifts_by_id = context.shifts_by_id
    result: dict[tuple[str, date], str] = {}
    for (employee_id, target_date), request in context.requests.items():
        if target_date != start_date:
            continue
        if request.request_type != RequestType.SHIFT or not request.shift_type_id:
            continue
        shift = shifts_by_id.get(request.shift_type_id)
        if shift and shift.category == ShiftCategory.POST_NIGHT:
            result[(employee_id, target_date)] = shift.id
    return result


def previous_final_allows_start_post_night(
    context: SchedulingContext,
    employee_id: str,
    post_night_shift_id: str,
) -> bool:
    previous = context.previous_assignments.get(
        (employee_id, context.period.start_date - timedelta(days=1))
    )
    return bool(
        previous
        and previous.shift_type.category == ShiftCategory.NIGHT
        and previous.shift_type.successor_day1_id == post_night_shift_id
    )


def start_post_night_previous_final_conflicts(
    context: SchedulingContext,
) -> list[dict[str, Any]]:
    if not context.has_previous_final_version:
        return []
    employees = {item.id: item for item in context.employees}
    shifts_by_id = context.shifts_by_id
    conflicts: list[dict[str, Any]] = []
    for (employee_id, target_date), shift_id in start_post_night_requests(context).items():
        if previous_final_allows_start_post_night(context, employee_id, shift_id):
            continue
        employee = employees.get(employee_id)
        shift = shifts_by_id.get(shift_id)
        previous = context.previous_assignments.get(
            (employee_id, context.period.start_date - timedelta(days=1))
        )
        previous_shift = previous.shift_type if previous else None
        conflicts.append(
            {
                "employee_id": employee_id,
                "employee_name": employee.name if employee else employee_id,
                "target_date": target_date,
                "shift_type_id": shift_id,
                "shift_symbol": shift.symbol if shift else shift_id,
                "previous_date": context.period.start_date - timedelta(days=1),
                "previous_shift_symbol": previous_shift.symbol if previous_shift else None,
            }
        )
    return conflicts


def protected_non_work_shift_ids_by_date(
    context: SchedulingContext,
    employee_id: str,
    *,
    rest_shift_id: str,
    paid_shift_id: str,
) -> dict[date, set[str]]:
    protected: dict[date, set[str]] = {}
    shifts = context.shifts_by_id
    context_dates = set(context.dates)

    def add_shift(target_date: date, shift_id: str | None) -> None:
        if target_date not in context_dates or not shift_id:
            return
        shift = shifts.get(shift_id)
        if not shift or shift.counts_as_work_day or shift.category == ShiftCategory.ABSENCE:
            return
        protected.setdefault(target_date, set()).add(shift_id)

    def add_night_derivatives(night_date: date, night_shift_id: str | None) -> None:
        if not night_shift_id:
            return
        night_shift = shifts.get(night_shift_id)
        if not night_shift or night_shift.category != ShiftCategory.NIGHT:
            return
        add_shift(night_date + timedelta(days=1), night_shift.successor_day1_id)
        add_shift(night_date + timedelta(days=2), rest_shift_id)

    for (request_employee_id, target_date), request_item in context.requests.items():
        if request_employee_id != employee_id:
            continue
        if request_item.request_type == RequestType.OFF:
            add_shift(target_date, rest_shift_id)
        elif request_item.request_type == RequestType.PAID_LEAVE:
            add_shift(target_date, request_item.shift_type_id or paid_shift_id)
        elif request_item.request_type == RequestType.SHIFT:
            add_shift(target_date, request_item.shift_type_id)
            add_night_derivatives(target_date, request_item.shift_type_id)
            shift = shifts.get(request_item.shift_type_id) if request_item.shift_type_id else None
            if shift and shift.category == ShiftCategory.POST_NIGHT:
                add_shift(target_date + timedelta(days=1), rest_shift_id)
        elif request_item.request_type == RequestType.GENERIC_NIGHT:
            for shift in context.shifts:
                if shift.category == ShiftCategory.NIGHT:
                    add_night_derivatives(target_date, shift.id)

    for (fixed_employee_id, target_date), shift_id in context.fixed_assignments.items():
        if fixed_employee_id != employee_id:
            continue
        add_shift(target_date, shift_id)
        add_night_derivatives(target_date, shift_id)
        fixed_shift = shifts.get(shift_id)
        if fixed_shift and fixed_shift.category == ShiftCategory.POST_NIGHT:
            add_shift(target_date + timedelta(days=1), rest_shift_id)

    previous_day = context.previous_assignments.get(
        (employee_id, context.period.start_date - timedelta(days=1))
    )
    two_days_before = context.previous_assignments.get(
        (employee_id, context.period.start_date - timedelta(days=2))
    )
    if previous_day and previous_day.shift_type.category == ShiftCategory.NIGHT:
        add_night_derivatives(previous_day.target_date, previous_day.shift_type_id)
    if two_days_before and two_days_before.shift_type.category == ShiftCategory.NIGHT:
        add_night_derivatives(two_days_before.target_date, two_days_before.shift_type_id)
    if previous_day and previous_day.is_after_night_work:
        add_shift(context.period.start_date, rest_shift_id)

    return protected


@dataclass(slots=True)
class StaffingGroupConstraint:
    rule_id: str
    name: str
    target_date: date
    min_count: int
    member_shift_type_ids: tuple[str, ...]

    def to_fingerprint(self) -> tuple[str, str, str, int, tuple[str, ...]]:
        return (
            self.rule_id,
            self.name,
            self.target_date.isoformat(),
            self.min_count,
            self.member_shift_type_ids,
        )


@dataclass(slots=True)
class PartPatternConstraint:
    shift_type_id: str
    replacement_shift_type_id: str
    source: str

    def to_fingerprint(self, employee_id: str, weekday: int) -> tuple[str, int, str, str, str]:
        return (
            employee_id,
            weekday,
            self.shift_type_id,
            self.replacement_shift_type_id,
            self.source,
        )


@dataclass(frozen=True, slots=True)
class PartReplacementRequirement:
    target_date: date
    marker: str
    shift_type_id: str
    required_count: int


@dataclass(frozen=True, slots=True)
class PartReplacementSource:
    employee_id: str
    employee_name: str
    target_date: date
    marker: str
    expected_shift_type_id: str
    replacement_shift_type_id: str
    request_type: RequestType | None
    requested_shift_type_id: str | None


def date_range(start: date, end: date) -> list[date]:
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def nth_weekday_in_month(target_date: date) -> int:
    return ((target_date.day - 1) // 7) + 1


def _part_marker(shift: ShiftType) -> str | None:
    if shift.code in {"3_PART", "SHIFT_PART_3"} or shift.symbol == "③" or "③" in shift.name:
        return "3"
    if shift.code in {"4_PART", "SHIFT_PART_4"} or shift.symbol == "④" or "④" in shift.name:
        return "4"
    return None


def part_replacement_floor(marker: str) -> Floor:
    return Floor.FLOOR_3 if marker == "3" else Floor.FLOOR_4


def employee_can_cover_part_replacement(employee: Employee, marker: str) -> bool:
    if marker == "34":
        return employee.employment_type == EmploymentType.FULL_TIME and employee.primary_floor in {
            Floor.FLOOR_3, Floor.FLOOR_4, Floor.COMMON,
        }
    return (
        employee.employment_type == EmploymentType.FULL_TIME
        and employee.primary_floor in {part_replacement_floor(marker), Floor.COMMON}
    )


def _looks_like_relief_late(shift: ShiftType) -> bool:
    return (
        shift.category == ShiftCategory.LATE
        and (
            shift.code
            in {
                "SHIFT_LATE_F",
                "LATE_F",
                "RELIEF_LATE",
                "SHIFT_RELIEF_LATE",
            }
            or "RELIEF" in shift.code
            or "LATE_FREE" in shift.code
            or "フリー" in shift.name
            or "遅F" in shift.name
            or shift.symbol == "遅F"
        )
    )


def _relief_late_shift_id(marker: str, shifts: list[ShiftType]) -> str | None:
    floor = part_replacement_floor(marker)
    preferred_codes = (
        ("3_RELIEF_LATE", "SHIFT_3_RELIEF_LATE", "3_LATE_FREE", "SHIFT_3_LATE_FREE")
        if marker == "3"
        else ("4_RELIEF_LATE", "SHIFT_4_RELIEF_LATE", "4_LATE_FREE", "SHIFT_4_LATE_FREE")
    )
    by_code = {shift.code: shift.id for shift in shifts}
    for code in preferred_codes:
        if code in by_code:
            return by_code[code]
    for shift in shifts:
        if shift.floor != floor:
            continue
        if _looks_like_relief_late(shift):
            return shift.id
    common_preferred_codes = {
        "SHIFT_LATE_F",
        "LATE_F",
        "RELIEF_LATE",
        "SHIFT_RELIEF_LATE",
    }
    for shift in shifts:
        if shift.floor == Floor.COMMON and shift.code in common_preferred_codes:
            return shift.id
    for shift in shifts:
        if shift.floor != Floor.COMMON:
            continue
        if _looks_like_relief_late(shift):
            return shift.id
    return None


def _relief_late_marker(shift: ShiftType) -> str | None:
    if shift.code in {"3_RELIEF_LATE", "SHIFT_3_RELIEF_LATE", "3_LATE_FREE", "SHIFT_3_LATE_FREE"}:
        return "3"
    if shift.code in {"4_RELIEF_LATE", "SHIFT_4_RELIEF_LATE", "4_LATE_FREE", "SHIFT_4_LATE_FREE"}:
        return "4"
    if shift.category != ShiftCategory.LATE or shift.floor not in {Floor.FLOOR_3, Floor.FLOOR_4}:
        return None
    if (
        "RELIEF" not in shift.code
        and "LATE_FREE" not in shift.code
        and "フリー" not in shift.name
        and shift.symbol != "遅F"
    ):
        return None
    return "3" if shift.floor == Floor.FLOOR_3 else "4"


def is_part_replacement_shift(shift: ShiftType) -> bool:
    return _relief_late_marker(shift) is not None or (
        shift.floor == Floor.COMMON and _looks_like_relief_late(shift)
    )


def part_replacement_shift_id_for_shift(
    shift: ShiftType,
    shifts: list[ShiftType],
) -> str | None:
    marker = _part_marker(shift)
    if not marker:
        return None
    return _relief_late_shift_id(marker, shifts)


def _part_default_for_date(
    context: SchedulingContext,
    employee_id: str,
    target_date: date,
) -> EmployeePartWeeklyDefault | EmployeePartNthWeekdayDefault | None:
    nth_key = (employee_id, nth_weekday_in_month(target_date), target_date.weekday())
    if nth_key in context.part_nth_weekday_defaults:
        return context.part_nth_weekday_defaults[nth_key]
    return context.part_weekly_defaults.get((employee_id, target_date.weekday()))


def _replacement_for_default(
    context: SchedulingContext,
    default: EmployeePartWeeklyDefault | EmployeePartNthWeekdayDefault | None,
) -> tuple[str | None, str | None]:
    if (
        default is None
        or default.request_type != RequestType.SHIFT
        or not default.shift_type_id
    ):
        return None, None
    default_shift = context.shifts_by_id.get(default.shift_type_id)
    if not default_shift:
        return default.shift_type_id, None
    return (
        default.shift_type_id,
        part_replacement_shift_id_for_shift(default_shift, context.shifts),
    )


def part_replacement_sources(context: SchedulingContext) -> list[PartReplacementSource]:
    sources: list[PartReplacementSource] = []
    present_markers: set[tuple[date, str]] = set()
    shifts_by_id = context.shifts_by_id
    for employee in context.employees:
        for target_date in context.dates:
            if not employee.is_available(target_date):
                continue
            if (employee.id, target_date) in context.part_replacement_exclusions:
                continue
            request_item = context.requests.get((employee.id, target_date))
            if (
                request_item
                and request_item.request_type == RequestType.SHIFT
                and request_item.shift_type_id
            ):
                requested_shift = shifts_by_id.get(request_item.shift_type_id)
                requested_marker = _part_marker(requested_shift) if requested_shift else None
                if requested_marker and not employee.excluded_from_staffing_count:
                    present_markers.add((target_date, requested_marker))
            default_shift_id: str | None = None
            expected_shift_id: str | None = None
            expected_replacement_shift_id: str | None = None
            pattern: PartPatternConstraint | None = None
            pattern_suppressed = False
            if employee.employment_type == EmploymentType.PART_TIME:
                default_shift_id, default_replacement_shift_id = _replacement_for_default(
                    context,
                    _part_default_for_date(context, employee.id, target_date),
                )
                pattern = context.part_patterns.get((employee.id, target_date.weekday()))
                pattern_suppressed = (
                    (employee.id, target_date) in context.part_default_suppressions
                )
                if default_replacement_shift_id:
                    expected_shift_id = default_shift_id
                    expected_replacement_shift_id = default_replacement_shift_id
                elif pattern and not pattern_suppressed:
                    expected_shift_id = pattern.shift_type_id
                    expected_replacement_shift_id = pattern.replacement_shift_type_id
            else:
                default_replacement_shift_id = None
            expected_part_is_working = bool(expected_shift_id and not request_item)
            if (
                request_item
                and request_item.request_type == RequestType.SHIFT
                and request_item.shift_type_id
            ):
                request_shift = shifts_by_id.get(request_item.shift_type_id)
                if not request_shift:
                    continue
                if expected_shift_id:
                    expected_shift = shifts_by_id.get(expected_shift_id)
                    expected_marker = _part_marker(expected_shift) if expected_shift else None
                    request_marker = _part_marker(request_shift)
                    expected_part_is_working = (
                        request_item.shift_type_id == expected_shift_id
                        or (expected_marker is not None and expected_marker == request_marker)
                    )
            if expected_replacement_shift_id:
                expected_shift = shifts_by_id.get(expected_shift_id) if expected_shift_id else None
                expected_marker = _part_marker(expected_shift) if expected_shift else None
                if not expected_marker:
                    continue
                if expected_part_is_working and not employee.excluded_from_staffing_count:
                    present_markers.add((target_date, expected_marker))
                    continue
                sources.append(
                    PartReplacementSource(
                        employee_id=employee.id,
                        employee_name=employee.name,
                        target_date=target_date,
                        marker=expected_marker,
                        expected_shift_type_id=expected_shift_id or "",
                        replacement_shift_type_id=expected_replacement_shift_id,
                        request_type=request_item.request_type if request_item else None,
                        requested_shift_type_id=(
                            request_item.shift_type_id if request_item else None
                        ),
                    )
                )

    # ③/④ replacement is needed only when nobody is actually assigned to that
    # marker on the date. Another employee's ③/④ request or default covers it.
    return sorted(
        (
            source
            for source in sources
            if (source.target_date, source.marker) not in present_markers
        ),
        key=lambda item: (item.target_date, item.marker, item.employee_name, item.employee_id),
    )


def part_replacement_requirements(context: SchedulingContext) -> list[PartReplacementRequirement]:
    missing: dict[tuple[date, str], set[str]] = {}
    for source in part_replacement_sources(context):
        key = (source.target_date, source.replacement_shift_type_id)
        missing.setdefault(key, set()).add(source.marker)

    shifts = context.shifts_by_id
    requirements = []
    for (day, shift_id), markers in sorted(missing.items()):
        credited_id = shifts[shift_id].credited_shift_id() or shift_id
        limit = context.staffing_exceptions.get((day, credited_id), len(markers))
        if limit is None:
            continue
        if limit == 1 and markers == {"3", "4"}:
            markers = {"34"}
        for marker in sorted(markers):
            requirements.append(PartReplacementRequirement(day, marker, shift_id, 1))
    return requirements


def part_replacement_additions(context: SchedulingContext) -> dict[tuple[date, str], int]:
    missing_part_additions: dict[tuple[date, str], int] = {}
    relief_request_additions: dict[tuple[date, str], int] = {}
    shifts_by_id = context.shifts_by_id
    for requirement in part_replacement_requirements(context):
        key = (requirement.target_date, requirement.shift_type_id)
        missing_part_additions[key] = missing_part_additions.get(key, 0) + requirement.required_count

    for employee in context.employees:
        for target_date in context.dates:
            if not employee.is_available(target_date):
                continue
            request_item = context.requests.get((employee.id, target_date))
            if (
                not request_item
                or request_item.request_type != RequestType.SHIFT
                or not request_item.shift_type_id
            ):
                continue
            request_shift = shifts_by_id.get(request_item.shift_type_id)
            if not request_shift or not is_part_replacement_shift(request_shift):
                continue
            key = (target_date, request_shift.id)
            relief_request_additions[key] = relief_request_additions.get(key, 0) + 1

    additions: dict[tuple[date, str], int] = {}
    for key in set(missing_part_additions) | set(relief_request_additions):
        day, shift_id = key
        credited_key = (day, shifts_by_id[shift_id].credited_shift_id() or shift_id)
        if credited_key in context.staffing_exceptions:
            continue
        additions[key] = max(
            missing_part_additions.get(key, 0),
            relief_request_additions.get(key, 0),
        )
    return additions


def resolve_staffing_rules(
    rules: list[StaffingRule],
    dates: list[date],
    shifts: list[ShiftType] | set[str],
    external_leaders: set[date] | None = None,
) -> tuple[dict[tuple[date, str], int], list[str]]:
    errors: list[str] = []
    active = [rule for rule in rules if rule.active is not False]
    resolved: dict[tuple[date, str], int] = {}
    external_leaders = external_leaders or set()
    required_one_shift_ids = {
        shift.id for shift in shifts if isinstance(shift, ShiftType) and shift.requires_one_staffing
    }
    shift_ids = {rule.shift_type_id for rule in active} | required_one_shift_ids
    for target_date in dates:
        for shift_id in shift_ids:
            date_rules = [
                rule
                for rule in active
                if rule.shift_type_id == shift_id
                and rule.scope == RuleScope.DATE
                and rule.target_date == target_date
            ]
            weekday_rules = [
                rule
                for rule in active
                if rule.shift_type_id == shift_id
                and rule.scope == RuleScope.WEEKDAY
                and rule.weekday == target_date.weekday()
            ]
            standard_rules = [
                rule
                for rule in active
                if rule.shift_type_id == shift_id and rule.scope == RuleScope.STANDARD
            ]
            candidates = date_rules or weekday_rules or standard_rules
            if len(candidates) > 1:
                errors.append(
                    f"{target_date.isoformat()}の勤務区分{shift_id}に同順位の人数ルールが複数あります"
                )
                continue
            if candidates:
                resolved[(target_date, shift_id)] = candidates[0].required_count
            elif shift_id in required_one_shift_ids:
                resolved[(target_date, shift_id)] = 1
    return resolved, errors


def resolve_staffing_group_rules(
    rules: list[StaffingGroupRule],
    dates: list[date],
    shifts: list[ShiftType],
) -> tuple[list[StaffingGroupConstraint], list[str]]:
    errors: list[str] = []
    active_shift_ids = {shift.id for shift in shifts}
    resolved: list[StaffingGroupConstraint] = []
    for rule in [item for item in rules if item.active is not False]:
        member_ids = tuple(member.shift_type_id for member in rule.members)
        if not member_ids:
            errors.append(f"勤務グループ「{rule.name}」に対象勤務が設定されていません")
            continue
        missing = [shift_id for shift_id in member_ids if shift_id not in active_shift_ids]
        if missing:
            errors.append(
                f"勤務グループ「{rule.name}」の対象勤務が存在しないか使用停止です: {', '.join(missing)}"
            )
            continue
        for target_date in dates:
            if rule.scope == RuleScope.WEEKDAY and rule.weekday != target_date.weekday():
                continue
            if rule.scope == RuleScope.DATE and rule.target_date != target_date:
                continue
            resolved.append(
                StaffingGroupConstraint(
                    rule_id=rule.id,
                    name=rule.name,
                    target_date=target_date,
                    min_count=rule.min_count,
                    member_shift_type_ids=member_ids,
                )
            )
    return resolved, errors


def load_context(
    session: Session,
    period_id: str,
    *,
    fixed_assignments: dict[tuple[str, date], str] | None = None,
    manual_fixed_assignments: set[tuple[str, date]] | None = None,
    holiday_target_overrides: dict[str, int] | None = None,
    staffing_group_relaxations: dict[tuple[str, date], int] | None = None,
) -> SchedulingContext:
    period = session.scalar(
        select(SchedulePeriod)
        .where(SchedulePeriod.id == period_id)
        .options(
            selectinload(SchedulePeriod.employee_settings),
            selectinload(SchedulePeriod.requests),
        )
        .execution_options(populate_existing=True)
    )
    if not period:
        raise SchedulingInputError(["対象期間が見つかりません"])
    dates = date_range(period.start_date, period.end_date)
    active_employees = session.scalars(
        select(Employee)
        .where(Employee.active)
        .options(
            selectinload(Employee.shift_bans),
            selectinload(Employee.shift_allow_list),
            selectinload(Employee.shift_category_bans),
            selectinload(Employee.sequence_bans),
            selectinload(Employee.category_sequence_bans),
            selectinload(Employee.weekday_bans),
            selectinload(Employee.weekday_category_bans),
            selectinload(Employee.part_weekly_defaults),
            selectinload(Employee.part_nth_weekday_defaults),
        )
        .execution_options(populate_existing=True)
        .order_by(Employee.display_order, Employee.code)
    ).all()
    active_employee_ids = {employee.id for employee in active_employees}
    employees = [
        employee
        for employee in active_employees
        if any(employee.is_available(day) for day in dates)
    ]
    shifts = session.scalars(
        select(ShiftType).where(ShiftType.active).order_by(ShiftType.display_order, ShiftType.code)
    ).all()
    settings = {item.employee_id: item for item in period.employee_settings}
    shift_bans = {
        (ban.employee_id, ban.shift_type_id)
        for employee in employees
        for ban in employee.shift_bans
    }
    shift_allow_lists = {
        (item.employee_id, item.shift_type_id)
        for employee in employees
        for item in employee.shift_allow_list
    }
    shift_allow_lists_by_employee: dict[str, set[str]] = {}
    for employee_id, shift_id in shift_allow_lists:
        shift_allow_lists_by_employee.setdefault(employee_id, set()).add(shift_id)
    category_bans = {
        (ban.employee_id, ban.category)
        for employee in employees
        for ban in employee.shift_category_bans
    }
    sequence_bans = {
        (ban.employee_id, ban.preceding_shift_type_id, ban.following_shift_type_id)
        for employee in employees
        for ban in employee.sequence_bans
    }
    category_sequence_bans = {
        (
            ban.employee_id,
            ban.preceding_shift_type_id,
            ban.preceding_category,
            ban.following_shift_type_id,
            ban.following_category,
        )
        for employee in employees
        for ban in employee.category_sequence_bans
    }
    weekday_bans = {
        (ban.employee_id, ban.nth, ban.weekday, ban.shift_type_id)
        for employee in employees
        for ban in employee.weekday_bans
    }
    weekday_category_bans = {
        (ban.employee_id, ban.nth, ban.weekday, ban.category)
        for employee in employees
        for ban in employee.weekday_category_bans
    }
    requests = {
        (item.employee_id, item.target_date): item
        for item in period.requests
        if item.employee_id in active_employee_ids
    }
    group_rule_rows = session.scalars(
        select(StaffingGroupRule)
        .where(StaffingGroupRule.active)
        .options(selectinload(StaffingGroupRule.members))
    ).all()
    external_rows = session.scalars(
        select(ExternalNightLeader).where(ExternalNightLeader.period_id == period_id)
    ).all()
    external_leaders = {item.target_date for item in external_rows}
    staffing, staffing_errors = resolve_staffing_rules([], dates, shifts, external_leaders)
    staffing_groups, staffing_group_errors = resolve_staffing_group_rules(
        group_rule_rows, dates, shifts
    )
    exceptions = session.scalars(
        select(StaffingException).where(StaffingException.period_id == period_id)
    ).all()
    staffing_exceptions = {
        (row.target_date, row.shift_type_id): row.count
        for row in exceptions if row.shift_type_id
    }
    group_counts = {
        (row.group_rule_id, row.target_date): row.count
        for row in exceptions if row.group_rule_id
    }
    staffing_groups = [
        replace(group, min_count=group_counts.get((group.rule_id, group.target_date), group.min_count) or 0)
        for group in staffing_groups
    ]
    # Apply all matching groups, even when a diagnostic probe relaxes the headcount.
    by_rule = {rule.id: rule.allowed_floors or {} for rule in group_rule_rows}
    group_floors: dict[tuple[date, str], set[str]] = {}
    for group in staffing_groups:
        if group_counts.get((group.rule_id, group.target_date), group.min_count) is None:
            continue
        for sid, floors in by_rule[group.rule_id].items():
            if sid in group.member_shift_type_ids:
                key = (group.target_date, sid)
                group_floors.setdefault(key, set(floors)).intersection_update(floors)
    original_groups = staffing_groups
    if staffing_group_relaxations:
        staffing_groups = [
            replace(
                group,
                min_count=min(group.min_count, staffing_group_relaxations.get(
                    (group.rule_id, group.target_date),
                    group.min_count,
                )),
            )
            for group in staffing_groups
        ]
    leader_ids = {shift.id for shift in shifts if shift.is_night_leader}
    for target_date in external_leaders:
        for leader_id in leader_ids:
            staffing[(target_date, leader_id)] = 0
    patterns = session.scalars(
        select(PartTimePattern).where(PartTimePattern.active)
    ).all()
    part_patterns = {
        (item.employee_id, item.weekday): PartPatternConstraint(
            shift_type_id=item.shift_type_id,
            replacement_shift_type_id=item.replacement_shift_type_id,
            source="PATTERN",
        )
        for item in patterns
    }
    part_weekly_defaults = {
        (item.employee_id, item.weekday): item
        for employee in employees
        for item in employee.part_weekly_defaults
    }
    part_nth_weekday_defaults = {
        (item.employee_id, item.nth, item.weekday): item
        for employee in employees
        for item in employee.part_nth_weekday_defaults
    }
    # PART_DEFAULT rows are snapshots created when a period is made. Rebuild them
    # from the current employee defaults so later edits also affect existing periods.
    requests = {
        key: item
        for key, item in requests.items()
        if item.source != "PART_DEFAULT"
    }
    for employee in employees:
        for target_date in dates:
            key = (employee.id, target_date)
            if key in requests or not employee.is_available(target_date):
                continue
            default = part_nth_weekday_defaults.get(
                (employee.id, nth_weekday_in_month(target_date), target_date.weekday())
            )
            if default is None:
                default = part_weekly_defaults.get((employee.id, target_date.weekday()))
            if default is None or default.request_type is None:
                continue
            requests[key] = ShiftRequest(
                period_id=period.id,
                employee_id=employee.id,
                target_date=target_date,
                request_type=default.request_type,
                shift_type_id=default.shift_type_id,
                source="PART_DEFAULT",
            )
    part_default_suppressions = {
        (employee.id, target_date)
        for employee in employees
        for target_date in dates
        if (
            (
                default := part_nth_weekday_defaults.get(
                    (
                        employee.id,
                        nth_weekday_in_month(target_date),
                        target_date.weekday(),
                    )
                )
            )
            is not None
            and default.request_type is None
        )
    }
    shifts_by_id = {shift.id: shift for shift in shifts}
    for key, default in part_weekly_defaults.items():
        if key in part_patterns:
            continue
        if default.request_type != RequestType.SHIFT or not default.shift_type_id:
            continue
        default_shift = shifts_by_id.get(default.shift_type_id)
        if not default_shift:
            continue
        marker = _part_marker(default_shift)
        if not marker:
            continue
        replacement_shift_id = _relief_late_shift_id(marker, list(shifts))
        if replacement_shift_id:
            part_patterns[key] = PartPatternConstraint(
                shift_type_id=default.shift_type_id,
                replacement_shift_type_id=replacement_shift_id,
                source="WEEKLY_DEFAULT",
            )

    previous_assignments: dict[tuple[str, date], Assignment] = {}
    has_previous_final_version = False
    previous_period = session.scalar(
        select(SchedulePeriod).where(SchedulePeriod.end_date == period.start_date - timedelta(days=1))
    )
    if previous_period:
        previous_version = session.scalar(
            select(ScheduleVersion)
            .where(
                ScheduleVersion.period_id == previous_period.id,
                ScheduleVersion.status == VersionStatus.FINAL,
            )
            .options(selectinload(ScheduleVersion.assignments))
        )
        if previous_version:
            has_previous_final_version = True
            previous_assignments = {
                (item.employee_id, item.target_date): item
                for item in previous_version.assignments
                if item.target_date >= period.start_date - timedelta(days=14)
            }

    errors = [*staffing_errors, *staffing_group_errors]
    valid_groups = {(g.rule_id, g.target_date) for g in staffing_groups}
    active_ids = {s.id for s in shifts}
    credit_ids = {s.credited_shift_id() for s in shifts} & active_ids
    for row in exceptions:
        day = row.target_date
        if row.group_rule_id and (row.group_rule_id, day) not in valid_groups:
            reason = "勤務グループが適用停止または対象曜日外です"
        elif row.shift_type_id and row.shift_type_id not in credit_ids:
            reason = "勤務区分が使用停止または人数算入先の対象外です"
        elif row.shift_type_id in leader_ids and day in external_leaders and row.count:
            reason = "外部夜勤リーダーの登録と内部リーダーの人数指定が競合しています"
        else:
            continue
        errors.append(f"{day}：{reason}。「必要人数」の日付別例外設定を修正または削除してください。")
    if not employees:
        errors.append("生成対象の職員が登録されていません")
    if not shifts:
        errors.append("勤務区分が登録されていません")
    for employee in employees:
        if employee.id not in settings:
            errors.append(f"{employee.name}の公休・有休設定が未入力です")
    for (employee_id, target_date), shift_request in requests.items():
        employee = next((item for item in employees if item.id == employee_id), None)
        if not employee:
            errors.append(
                f"{target_date.isoformat()}の希望に在籍期間外の職員が含まれています"
            )
        elif not employee.is_available(target_date):
            errors.append(f"{employee.name}の在籍期間外に希望が入力されています")
        if shift_request.shift_type_id and not any(
            shift.id == shift_request.shift_type_id for shift in shifts
        ):
            employee_label = employee.name if employee else shift_request.employee_id
            shift_label = (
                shift_request.shift_type.symbol
                if shift_request.shift_type is not None
                else shift_request.shift_type_id
            )
            errors.append(
                f"{employee_label} {target_date.isoformat()} {shift_label}: "
                "希望勤務が使用停止または存在しない勤務区分です。勤務区分の使用状態を確認してください。"
            )
    resolved_fixed_assignments = fixed_assignments or {}
    resolved_manual_fixed_assignments = (
        manual_fixed_assignments
        if manual_fixed_assignments is not None
        else set(resolved_fixed_assignments)
    )
    fingerprint_payload: dict[str, Any] = {
        "period": period.to_dict(),
        # List visibility is not a scheduling condition.
        "employees": [
            {k: v for k, v in item.to_dict().items() if k != "hidden_from_list"}
            for item in employees
        ],
        "shifts": [item.to_dict() for item in shifts],
        "settings": [
            {
                "employee_id": item.employee_id,
                "holiday": item.holiday_target_units,
                "paid": item.paid_leave_target_units,
                "max": item.max_consecutive_days_override,
            }
            for item in period.employee_settings
        ],
        "requests": [item.to_dict() for item in period.requests],
        "staffing_exceptions": sorted(
            (row.target_date.isoformat(), "shift" if row.shift_type_id else "group",
             row.shift_type_id or row.group_rule_id, row.count)
            for row in exceptions
        ),
        "staffing": sorted(
            (target_date.isoformat(), shift_id, count)
            for (target_date, shift_id), count in staffing.items()
        ),
        "staffing_groups": sorted(item.to_fingerprint() for item in staffing_groups),
        **({"group_floors": sorted((day.isoformat(), sid, sorted(floors))
                                    for (day, sid), floors in group_floors.items())}
           if group_floors else {}),
        "shift_bans": sorted(shift_bans),
        "shift_allow_lists": sorted(shift_allow_lists),
        "category_bans": sorted(
            (employee_id, category.value) for employee_id, category in category_bans
        ),
        "sequence_bans": sorted(sequence_bans),
        "category_sequence_bans": sorted(
            (
                employee_id,
                preceding_shift_id,
                preceding_category.value if preceding_category else None,
                following_shift_id,
                following_category.value if following_category else None,
            )
            for (
                employee_id,
                preceding_shift_id,
                preceding_category,
                following_shift_id,
                following_category,
            ) in category_sequence_bans
        ),
        "weekday_bans": sorted(weekday_bans),
        "weekday_category_bans": sorted(
            (employee_id, nth, weekday, category.value)
            for employee_id, nth, weekday, category in weekday_category_bans
        ),
        "part_weekly_defaults": sorted(
            (
                employee_id,
                weekday,
                default.request_type.value if default.request_type else None,
                default.shift_type_id,
            )
            for (employee_id, weekday), default in part_weekly_defaults.items()
        ),
        "part_nth_weekday_defaults": sorted(
            (
                employee_id,
                nth,
                weekday,
                default.request_type.value if default.request_type else None,
                default.shift_type_id,
            )
            for (employee_id, nth, weekday), default in part_nth_weekday_defaults.items()
        ),
        "part_default_suppressions": sorted(
            (employee_id, target_date.isoformat())
            for employee_id, target_date in part_default_suppressions
        ),
        "part_patterns": sorted(
            pattern.to_fingerprint(employee_id, weekday)
            for (employee_id, weekday), pattern in part_patterns.items()
        ),
        "fixed": sorted(
            (employee_id, target_date.isoformat(), shift_id)
            for (employee_id, target_date), shift_id in resolved_fixed_assignments.items()
        ),
        "manual_fixed": sorted(
            (employee_id, target_date.isoformat())
            for employee_id, target_date in resolved_manual_fixed_assignments
        ),
        "holiday_target_overrides": sorted((holiday_target_overrides or {}).items()),
        "staffing_group_relaxations": sorted(
            (rule_id, target_date.isoformat(), min_count)
            for (rule_id, target_date), min_count in (staffing_group_relaxations or {}).items()
        ),
        "has_previous_final_version": has_previous_final_version,
        "previous_assignments": sorted(
            (employee_id, target_date.isoformat(), item.shift_type_id)
            for (employee_id, target_date), item in previous_assignments.items()
        ),
    }
    from shift_planner.services.conditions import build_snapshot

    snapshot = build_snapshot({
        **fingerprint_payload,
        "requests": [item.to_dict() for item in requests.values()],
        "staffing_groups": [item.to_fingerprint() for item in original_groups],
        "external_leaders": [(day.isoformat(),) for day in external_leaders],
    })
    if errors:
        error = SchedulingInputError(errors)
        error.condition_snapshot = snapshot
        raise error
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return SchedulingContext(
        period=period,
        dates=dates,
        employees=list(employees),
        shifts=list(shifts),
        settings=settings,
        shift_bans=shift_bans,
        shift_allow_lists=shift_allow_lists,
        shift_allow_lists_by_employee=shift_allow_lists_by_employee,
        category_bans=category_bans,
        sequence_bans=sequence_bans,
        category_sequence_bans=category_sequence_bans,
        weekday_bans=weekday_bans,
        weekday_category_bans=weekday_category_bans,
        requests=requests,
        staffing=staffing,
        staffing_exceptions=staffing_exceptions,
        staffing_groups=staffing_groups,
        group_floors=group_floors,
        part_patterns=part_patterns,
        part_weekly_defaults=part_weekly_defaults,
        part_nth_weekday_defaults=part_nth_weekday_defaults,
        part_default_suppressions=part_default_suppressions,
        external_leaders=external_leaders,
        previous_assignments=previous_assignments,
        has_previous_final_version=has_previous_final_version,
        fixed_assignments=resolved_fixed_assignments,
        manual_fixed_assignments=resolved_manual_fixed_assignments,
        holiday_target_overrides=holiday_target_overrides or {},
        input_fingerprint=fingerprint,
        condition_snapshot=snapshot,
    )
