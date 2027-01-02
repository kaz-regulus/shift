from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Any

from shift_planner.domain import EmploymentType, Floor, RequestType, ShiftCategory
from shift_planner.models import Employee, ShiftRequest, ShiftType
from shift_planner.services.request_day_shifts import is_request_day_shift_allowed
from shift_planner.services.shift_helpers import is_extra_early_shift

SYSTEM_CATEGORIES = {
    ShiftCategory.POST_NIGHT,
    ShiftCategory.REST,
    ShiftCategory.PAID_LEAVE,
}

WEEKDAY_LABELS = ("月曜", "火曜", "水曜", "木曜", "金曜", "土曜", "日曜")
CATEGORY_LABELS = {
    ShiftCategory.EARLY: "早出",
    ShiftCategory.DAY: "日勤",
    ShiftCategory.LATE: "遅出",
    ShiftCategory.NIGHT: "夜勤",
    ShiftCategory.POST_NIGHT: "明け",
    ShiftCategory.REST: "公休",
    ShiftCategory.PAID_LEAVE: "有休",
    ShiftCategory.ABSENCE: "欠勤",
    ShiftCategory.TRAINING: "研修",
    ShiftCategory.TRAVEL: "出張",
    ShiftCategory.OTHER: "その他",
}
EXPLICIT_REQUEST_SOURCES = {"UI", "EXCEL", "TEST"}


@dataclass(frozen=True, slots=True)
class ShiftRestrictionReason:
    code: str
    restriction_type: str
    reason: str
    suggestion: str
    overridable_by_request: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_explicit_shift_request(
    request: ShiftRequest | None,
    shift_id: str | None = None,
) -> bool:
    if (
        request is None
        or request.request_type != RequestType.SHIFT
        or not request.shift_type_id
        or request.source not in EXPLICIT_REQUEST_SOURCES
    ):
        return False
    return shift_id is None or request.shift_type_id == shift_id


def nth_weekday_in_month(target_date: date) -> int:
    return ((target_date.day - 1) // 7) + 1


def shift_ban_reasons(
    context: Any,
    employee_id: str,
    target_date: date,
    shift: ShiftType,
) -> list[ShiftRestrictionReason]:
    reasons: list[ShiftRestrictionReason] = []
    shift_id = shift.id
    if (employee_id, shift_id) in context.shift_bans:
        reasons.append(
            ShiftRestrictionReason(
                code="SHIFT_BAN",
                restriction_type="勤務種禁止",
                reason=f"勤務種「{shift.symbol}」の禁止",
                suggestion="職員詳細の勤務種禁止を確認してください。",
                overridable_by_request=True,
            )
        )
    if (employee_id, shift.category) in getattr(context, "category_bans", set()):
        category_label = CATEGORY_LABELS.get(shift.category, shift.category.value)
        reasons.append(
            ShiftRestrictionReason(
                code="SHIFT_CATEGORY_BAN",
                restriction_type="勤務分類禁止",
                reason=f"{category_label}分類の禁止",
                suggestion="職員詳細の勤務分類禁止を確認してください。",
                overridable_by_request=True,
            )
        )
    nth = nth_weekday_in_month(target_date)
    weekday = target_date.weekday()
    weekday_label = WEEKDAY_LABELS[weekday]
    for configured_nth in (0, nth):
        prefix = f"毎週{weekday_label}" if configured_nth == 0 else f"第{nth}{weekday_label}"
        if (employee_id, configured_nth, weekday, shift_id) in context.weekday_bans:
            reasons.append(
                ShiftRestrictionReason(
                    code="WEEKDAY_SHIFT_BAN",
                    restriction_type="曜日別勤務種禁止",
                    reason=f"{prefix}の勤務種「{shift.symbol}」禁止",
                    suggestion="職員詳細の曜日別勤務種禁止を確認してください。",
                    overridable_by_request=True,
                )
            )
        if (employee_id, configured_nth, weekday, shift.category) in getattr(
            context, "weekday_category_bans", set()
        ):
            category_label = CATEGORY_LABELS.get(shift.category, shift.category.value)
            reasons.append(
                ShiftRestrictionReason(
                    code="WEEKDAY_SHIFT_CATEGORY_BAN",
                    restriction_type="曜日別勤務分類禁止",
                    reason=f"{prefix}の{category_label}禁止",
                    suggestion="職員詳細の曜日別勤務分類禁止を確認してください。",
                    overridable_by_request=True,
                )
            )
    return reasons


def is_shift_banned(context: Any, employee_id: str, target_date: date, shift: ShiftType) -> bool:
    return bool(shift_ban_reasons(context, employee_id, target_date, shift))


def is_outside_shift_allow_list(context: Any, employee_id: str, shift: ShiftType) -> bool:
    if not shift.counts_as_work_day:
        return False
    allowed_shift_ids = getattr(context, "shift_allow_lists_by_employee", {}).get(
        employee_id, set()
    )
    return bool(allowed_shift_ids) and shift.id not in allowed_shift_ids


def shift_matches_target(
    shift: ShiftType,
    shift_id: str | None,
    category: ShiftCategory | None,
) -> bool:
    if shift_id is not None:
        return shift.id == shift_id
    return category is not None and shift.category == category


def is_sequence_banned(
    context: Any,
    employee_id: str,
    preceding_shift: ShiftType,
    following_shift: ShiftType,
) -> bool:
    if (employee_id, preceding_shift.id, following_shift.id) in context.sequence_bans:
        return True
    for (
        ban_employee_id,
        preceding_shift_id,
        preceding_category,
        following_shift_id,
        following_category,
    ) in getattr(context, "category_sequence_bans", set()):
        if ban_employee_id != employee_id:
            continue
        if not shift_matches_target(
            preceding_shift,
            preceding_shift_id,
            preceding_category,
        ):
            continue
        if shift_matches_target(following_shift, following_shift_id, following_category):
            return True
    return False


def is_floor_allowed(
    employee: Employee,
    shift: ShiftType,
    *,
    phase: int = 1,
    request_mode: bool = False,
) -> bool:
    if shift.floor in {Floor.NONE, Floor.COMMON}:
        return True
    if employee.primary_floor == Floor.COMMON:
        return True
    if employee.primary_floor == shift.floor:
        return True
    if request_mode:
        return False
    return phase >= 3 and employee.can_cross_floor_support


def shift_restriction_reasons(
    context: Any,
    employee: Employee,
    target_date: date,
    shift: ShiftType,
    *,
    phase: int = 1,
    request_mode: bool = False,
    ignore_employee_bans: bool = False,
    ignore_floor_restriction: bool = False,
) -> list[ShiftRestrictionReason]:
    reasons: list[ShiftRestrictionReason] = []
    if shift.category == ShiftCategory.ABSENCE:
        return [
            ShiftRestrictionReason(
                code="ABSENCE_SYSTEM_ONLY",
                restriction_type="システム勤務",
                reason="欠勤は欠勤登録からのみ配置できます",
                suggestion="欠勤登録を使用してください。",
            )
        ]
    if not ignore_employee_bans:
        reasons.extend(shift_ban_reasons(context, employee.id, target_date, shift))
    if shift.category in SYSTEM_CATEGORIES:
        return reasons
    if is_outside_shift_allow_list(context, employee.id, shift):
        reasons.append(
            ShiftRestrictionReason(
                code="SHIFT_ALLOW_LIST",
                restriction_type="勤務種既定",
                reason=f"勤務種既定に「{shift.symbol}」が含まれていません",
                suggestion="職員詳細の勤務種既定を確認してください。",
            )
        )
    if shift.part_time_only and employee.employment_type != EmploymentType.PART_TIME:
        reasons.append(
            ShiftRestrictionReason(
                code="PART_TIME_ONLY",
                restriction_type="雇用区分",
                reason=f"「{shift.symbol}」はパート限定勤務です",
                suggestion="勤務希望または職員の雇用区分を確認してください。",
            )
        )
    if not is_request_day_shift_allowed(employee, shift):
        reasons.append(
            ShiftRestrictionReason(
                code="FULL_TIME_ONLY",
                restriction_type="雇用区分",
                reason=f"「{shift.symbol}」は正社員限定勤務です",
                suggestion="勤務希望または職員の雇用区分を確認してください。",
            )
        )
    if is_extra_early_shift(shift) and not employee.can_extra_early:
        reasons.append(
            ShiftRestrictionReason(
                code="EXTRA_EARLY_NOT_ALLOWED",
                restriction_type="バイト早出",
                reason="バイト早出が許可されていません",
                suggestion="職員詳細の「バイト早出を許可」を確認してください。",
            )
        )
    if shift.category == ShiftCategory.NIGHT:
        if not employee.can_work_night:
            reasons.append(
                ShiftRestrictionReason(
                    code="NIGHT_NOT_ALLOWED",
                    restriction_type="夜勤権限",
                    reason="夜勤が許可されていません",
                    suggestion="職員詳細の「夜勤」を確認してください。",
                )
            )
        if shift.is_night_leader and not employee.can_be_night_leader:
            reasons.append(
                ShiftRestrictionReason(
                    code="NIGHT_LEADER_NOT_ALLOWED",
                    restriction_type="夜勤リーダー権限",
                    reason="夜勤リーダーが許可されていません",
                    suggestion="職員詳細の「ヤ」を確認してください。",
                )
            )
    floors = getattr(context, "group_floors", {}).get((target_date, shift.id))
    if not ignore_floor_restriction and floors is not None and employee.primary_floor.value not in floors:
        reasons.append(
            ShiftRestrictionReason(
                code="GROUP_FLOOR_NOT_ALLOWED",
                restriction_type="勤務グループの所属",
                reason=f"「{shift.symbol}」の自動配置対象に所属が含まれていません",
                suggestion="勤務グループ詳細の自動配置の所属を確認してください。",
                overridable_by_request=True,
            )
        )
    if not ignore_floor_restriction and not is_floor_allowed(
        employee, shift, phase=phase, request_mode=request_mode
    ):
        reasons.append(
            ShiftRestrictionReason(
                code="FLOOR_NOT_ALLOWED",
                restriction_type="所属",
                reason=f"所属外の勤務「{shift.symbol}」",
                suggestion="職員の所属または勤務区分の所属を確認してください。",
                overridable_by_request=True,
            )
        )
    return reasons


def is_shift_allowed(
    context: Any,
    employee: Employee,
    target_date: date,
    shift: ShiftType,
    *,
    phase: int = 1,
    request_mode: bool = False,
    ignore_employee_bans: bool = False,
    ignore_floor_restriction: bool = False,
) -> bool:
    return not shift_restriction_reasons(
        context,
        employee,
        target_date,
        shift,
        phase=phase,
        request_mode=request_mode,
        ignore_employee_bans=ignore_employee_bans,
        ignore_floor_restriction=ignore_floor_restriction,
    )


def requested_recovery_work(context: Any, employee_id: str, day: date) -> set[str]:
    """Only explicitly requested work can override a recovery day."""
    request = context.requests.get((employee_id, day))
    if not request or request.source not in EXPLICIT_REQUEST_SOURCES:
        return set()
    if request.request_type == RequestType.GENERIC_NIGHT:
        return {s.id for s in context.shifts if s.category == ShiftCategory.NIGHT}
    if is_explicit_shift_request(request):
        shift = context.shifts_by_id.get(request.shift_type_id)
        if shift and shift.category not in SYSTEM_CATEGORIES and shift.category != ShiftCategory.ABSENCE:
            return {shift.id}
    return set()


def recovery_override_ids(context: Any, employee_id: str, day: date) -> set[str]:
    """Do not schedule an optional night that would create a recovery violation."""
    work = requested_recovery_work(context, employee_id, day)
    if not work:
        return set()
    night = day - timedelta(days=2)
    if night < context.period.start_date:
        return work
    for when, category in ((night, ShiftCategory.NIGHT), (night + timedelta(days=1), ShiftCategory.POST_NIGHT)):
        key = (employee_id, when)
        request = context.requests.get(key)
        if request and request.source in EXPLICIT_REQUEST_SOURCES:
            if category == ShiftCategory.NIGHT and request.request_type == RequestType.GENERIC_NIGHT:
                return work
            shift = context.shifts_by_id.get(request.shift_type_id)
            if is_explicit_shift_request(request) and shift and shift.category == category:
                return work
        fixed = context.shifts_by_id.get(context.fixed_assignments.get(key))
        if fixed and fixed.category == category:
            return work
    return set()
