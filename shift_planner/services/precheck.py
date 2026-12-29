from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from shift_planner.domain import RequestType, ShiftCategory
from shift_planner.models import (
    Employee,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ShiftRequest,
    ShiftType,
)
from shift_planner.services.half_day_policy import (
    AUTO_HALF_HOLIDAY_CODES,
    MAX_HALF_HOLIDAY_ASSIGNMENTS,
    auto_half_holiday_limit,
    can_auto_half_holiday,
)
from shift_planner.services.holiday_policy import enforces_holiday_target
from shift_planner.services.period_settings import ensure_period_employee_settings
from shift_planner.services.simultaneous_staffing import saturated_staffing, staffing_candidate
from shift_planner.services.solver import night_recovery_shift_ids, staffing_count_bounds
from shift_planner.services.staffing_overrides import staffing_warnings
from shift_planner.services.restrictions import (
    requested_recovery_work,
    is_explicit_shift_request,
    is_sequence_banned,
    is_shift_allowed,
    shift_ban_reasons,
    shift_restriction_reasons,
)
from shift_planner.services.scheduling_context import (
    SchedulingContext,
    employee_can_cover_part_replacement,
    load_context,
    part_replacement_requirements,
    start_post_night_previous_final_conflicts,
)


def _request_constraint_issue(
    employee: Employee,
    target_date: date,
    shift: ShiftType,
    reason: Any,
    *,
    severity: str,
    code: str,
    overridden: bool = False,
) -> dict[str, Any]:
    if overridden and reason.code == "FLOOR_NOT_ALLOWED":
        suffix = "を勤務希望によりこの日だけ許可しました。"
    elif overridden:
        suffix = "を勤務希望により一時解除しました。"
    else:
        suffix = "と競合しているため配置できません。"
    return {
        "code": code,
        "severity": severity,
        "employee_id": employee.id,
        "employee_name": employee.name,
        "target_date": target_date.isoformat(),
        "shift_type_id": shift.id,
        "shift_symbol": shift.symbol,
        "restriction_type": reason.restriction_type,
        "reason": reason.reason,
        "message": (
            f"{employee.name} {target_date.isoformat()} {shift.symbol}: "
            f"{reason.reason}{suffix}"
        ),
        "suggestion": "" if overridden else reason.suggestion,
    }


def requested_shift_constraint_issues(
    context: SchedulingContext,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    ban_overrides: list[dict[str, Any]] = []
    employees = {employee.id: employee for employee in context.employees}
    for (employee_id, target_date), request in context.requests.items():
        if request.request_type != RequestType.SHIFT or not request.shift_type_id:
            continue
        employee = employees.get(employee_id)
        shift = context.shifts_by_id.get(request.shift_type_id)
        if not employee or not shift:
            continue
        explicit_request = is_explicit_shift_request(request, shift.id)
        if explicit_request:
            for reason in shift_ban_reasons(context, employee.id, target_date, shift):
                ban_overrides.append(
                    _request_constraint_issue(
                        employee,
                        target_date,
                        shift,
                        reason,
                        severity="WARNING",
                        code="REQUEST_BAN_OVERRIDDEN",
                        overridden=True,
                    )
                )
            floor_reasons = shift_restriction_reasons(
                context,
                employee,
                target_date,
                shift,
                phase=5,
                request_mode=True,
                ignore_employee_bans=True,
            )
            for reason in floor_reasons:
                if reason.code != "FLOOR_NOT_ALLOWED":
                    continue
                ban_overrides.append(
                    _request_constraint_issue(
                        employee,
                        target_date,
                        shift,
                        reason,
                        severity="WARNING",
                        code="REQUEST_FLOOR_OVERRIDDEN",
                        overridden=True,
                    )
                )
        for reason in shift_restriction_reasons(
            context,
            employee,
            target_date,
            shift,
            phase=5,
            request_mode=True,
            ignore_employee_bans=explicit_request,
            ignore_floor_restriction=explicit_request,
        ):
            issues.append(
                _request_constraint_issue(
                    employee,
                    target_date,
                    shift,
                    reason,
                    severity="ERROR",
                    code="REQUEST_SHIFT_RESTRICTION_CONFLICT",
                )
            )
    return issues, ban_overrides


def _request_label(context: SchedulingContext, request: ShiftRequest) -> str:
    if request.request_type == RequestType.OFF:
        return "希望休"
    if request.request_type == RequestType.PAID_LEAVE:
        return "有休希望"
    if request.request_type == RequestType.GENERIC_NIGHT:
        return "夜勤希望"
    if request.shift_type_id:
        shift = context.shifts_by_id.get(request.shift_type_id)
        if shift:
            return f"勤務希望「{shift.symbol}」"
    return "別の勤務希望"


def _is_rest_request(context: SchedulingContext, request: ShiftRequest | None) -> bool:
    if request is None:
        return False
    if request.request_type == RequestType.OFF:
        return True
    if request.request_type != RequestType.SHIFT or not request.shift_type_id:
        return False
    shift = context.shifts_by_id.get(request.shift_type_id)
    return bool(shift and shift.category == ShiftCategory.REST)


def _start_post_night_issue(
    context: SchedulingContext, employee: Employee, post: ShiftType,
) -> dict[str, Any] | None:
    start = context.period.start_date
    following = start + timedelta(days=1)
    request = context.requests.get((employee.id, following))
    if not request or request.request_type not in {RequestType.SHIFT, RequestType.GENERIC_NIGHT}:
        return None
    label = _request_label(context, request)
    if request.shift_type_id not in night_recovery_shift_ids(context, employee, following, phase=5, include_requests=False):
        conflict = following
        reason = f"明け翌日の{following}に{label}は配置できません。"
        suggestion = f"{following}の希望を公休または有休にできるか確認してください。"
        code = "START_POST_NIGHT_RECOVERY_CONFLICT"
    else:
        shift = context.shifts_by_id.get(request.shift_type_id)
        if not shift or shift.category not in {ShiftCategory.EARLY, ShiftCategory.DAY, ShiftCategory.LATE}:
            return None
        conflict = following + timedelta(days=1)
        next_request = context.requests.get((employee.id, conflict))
        if not next_request or _is_rest_request(context, next_request):
            return None
        reason = (
            f"明け翌日の{following}に{label}を入れると{conflict}は公休必須ですが、"
            f"{_request_label(context, next_request)}が入力されています。"
        )
        suggestion = f"{following}の出勤希望または{conflict}の希望と、公休数を確認してください。"
        code = "START_POST_NIGHT_WORK_REST_CONFLICT"
    return {
        "code": code, "severity": "ERROR",
        "employee_id": employee.id, "employee_name": employee.name,
        "target_date": start.isoformat(), "conflict_date": conflict.isoformat(),
        "shift_type_id": post.id, "shift_symbol": post.symbol,
        "restriction_type": "初日の明け後の勤務", "reason": reason,
        "message": f"{employee.name} {start}「{post.symbol}」の後の希望が競合しています。{reason}",
        "suggestion": suggestion,
    }


def night_request_chain_issues(context: SchedulingContext) -> list[dict[str, Any]]:
    """Return deterministic conflicts between requests and night succession rules."""
    issues: list[dict[str, Any]] = []
    employees = {employee.id: employee for employee in context.employees}
    shifts = context.shifts_by_id

    for (employee_id, target_date), request in sorted(
        context.requests.items(),
        key=lambda item: (item[0][1], item[0][0]),
    ):
        if request.request_type != RequestType.SHIFT or not request.shift_type_id:
            continue
        employee = employees.get(employee_id)
        shift = shifts.get(request.shift_type_id)
        if not employee or not shift:
            continue

        if shift.category == ShiftCategory.NIGHT:
            if shift.is_night_leader and target_date in context.external_leaders:
                issues.append(
                    {
                        "code": "EXTERNAL_NIGHT_LEADER_REQUEST_CONFLICT",
                        "severity": "ERROR",
                        "employee_id": employee.id,
                        "employee_name": employee.name,
                        "target_date": target_date.isoformat(),
                        "shift_type_id": shift.id,
                        "shift_symbol": shift.symbol,
                        "restriction_type": "外部夜勤リーダー",
                        "reason": "同じ日に外部夜勤リーダーが登録されています",
                        "message": (
                            f"{employee.name} {target_date.isoformat()} {shift.symbol}: "
                            "同じ日に外部夜勤リーダーが登録されているため、"
                            "内部職員の夜勤リーダーを配置できません。"
                        ),
                        "suggestion": (
                            "外部夜勤リーダー名を削除するか、内部職員のヤ希望を変更してください。"
                        ),
                    }
                )

            day1 = target_date + timedelta(days=1)
            day1_request = context.requests.get((employee.id, day1))
            if day1 in context.dates and day1_request is not None and not (
                day1_request.request_type == RequestType.SHIFT
                and day1_request.shift_type_id == shift.successor_day1_id
            ):
                successor = shifts.get(shift.successor_day1_id or "")
                successor_label = successor.symbol if successor else "明け"
                issues.append(
                    {
                        "code": "NIGHT_DAY1_REQUEST_CONFLICT",
                        "severity": "ERROR",
                        "employee_id": employee.id,
                        "employee_name": employee.name,
                        "target_date": target_date.isoformat(),
                        "conflict_date": day1.isoformat(),
                        "shift_type_id": shift.id,
                        "shift_symbol": shift.symbol,
                        "restriction_type": "夜勤後の明け",
                        "reason": (
                            f"翌日の{day1.isoformat()}は{successor_label}が必須ですが、"
                            f"{_request_label(context, day1_request)}が入力されています"
                        ),
                        "message": (
                            f"{employee.name} {target_date.isoformat()} {shift.symbol}: "
                            f"翌日の{day1.isoformat()}は{successor_label}が必要ですが、"
                            f"{_request_label(context, day1_request)}と競合しています。"
                        ),
                        "suggestion": (
                            f"{day1.isoformat()}を{successor_label}に変更するか、"
                            f"{target_date.isoformat()}の{shift.symbol}希望を変更してください。"
                        ),
                    }
                )

            day2 = target_date + timedelta(days=2)
            day2_request = context.requests.get((employee.id, day2))
            day2_requested_shift = (
                shifts.get(day2_request.shift_type_id)
                if day2_request and day2_request.shift_type_id
                else None
            )
            day2_is_allowed_work = bool(
                day2_request
                and day2_request.request_type == RequestType.SHIFT
                and employee.can_after_night_work
                and day2_requested_shift
                and day2_requested_shift.category
                in {ShiftCategory.EARLY, ShiftCategory.DAY, ShiftCategory.LATE}
            )
            if (
                day2 in context.dates
                and day2_request is not None
                and not _is_rest_request(context, day2_request)
                and day2_request.request_type != RequestType.PAID_LEAVE
                and not (
                    day2_requested_shift
                    and day2_requested_shift.category == ShiftCategory.PAID_LEAVE
                )
                and not day2_is_allowed_work
            ):
                issues.append(
                    {
                        "code": "NIGHT_DAY2_REQUEST_CONFLICT",
                        "severity": "ERROR",
                        "employee_id": employee.id,
                        "employee_name": employee.name,
                        "target_date": target_date.isoformat(),
                        "conflict_date": day2.isoformat(),
                        "shift_type_id": shift.id,
                        "shift_symbol": shift.symbol,
                        "restriction_type": "夜勤明け翌日の休み",
                        "reason": (
                            f"夜勤2日後の{day2.isoformat()}は休または有休が必要ですが、"
                            f"{_request_label(context, day2_request)}が入力されています"
                        ),
                        "message": (
                            f"{employee.name} {target_date.isoformat()} {shift.symbol}: "
                            f"夜勤2日後の{day2.isoformat()}は休または有休が必要ですが、"
                            f"{_request_label(context, day2_request)}と競合しています。"
                        ),
                        "suggestion": (
                            f"{day2.isoformat()}を休または有休に変更するか、"
                            f"{target_date.isoformat()}の{shift.symbol}希望を変更してください。"
                        ),
                    }
                )

            if day2_is_allowed_work:
                day3 = target_date + timedelta(days=3)
                day3_request = context.requests.get((employee.id, day3))
                if (
                    day3 in context.dates
                    and day3_request is not None
                    and not _is_rest_request(context, day3_request)
                ):
                    issues.append(
                        {
                            "code": "AFTER_NIGHT_WORK_DAY3_REQUEST_CONFLICT",
                            "severity": "ERROR",
                            "employee_id": employee.id,
                            "employee_name": employee.name,
                            "target_date": target_date.isoformat(),
                            "conflict_date": day3.isoformat(),
                            "shift_type_id": shift.id,
                            "shift_symbol": shift.symbol,
                            "restriction_type": "明け翌日出勤後の休み",
                            "reason": (
                                f"夜勤2日後に出勤する場合は{day3.isoformat()}が休必須ですが、"
                                f"{_request_label(context, day3_request)}が入力されています"
                            ),
                            "message": (
                                f"{employee.name} {target_date.isoformat()} {shift.symbol}: "
                                f"夜勤2日後に出勤するため{day3.isoformat()}は休が必要ですが、"
                                f"{_request_label(context, day3_request)}と競合しています。"
                            ),
                            "suggestion": f"{day3.isoformat()}を休に変更してください。",
                        }
                    )

        if shift.category == ShiftCategory.POST_NIGHT:
            if target_date == context.period.start_date and not context.has_previous_final_version:
                issue = _start_post_night_issue(context, employee, shift)
                if issue:
                    issues.append(issue)
            previous_date = target_date - timedelta(days=1)
            matching_nights = [
                candidate
                for candidate in context.shifts
                if candidate.category == ShiftCategory.NIGHT
                and candidate.successor_day1_id == shift.id
            ]
            if (
                previous_date in context.external_leaders
                and matching_nights
                and all(candidate.is_night_leader for candidate in matching_nights)
            ):
                issues.append(
                    {
                        "code": "EXTERNAL_NIGHT_LEADER_POST_REQUEST_CONFLICT",
                        "severity": "ERROR",
                        "employee_id": employee.id,
                        "employee_name": employee.name,
                        "target_date": target_date.isoformat(),
                        "conflict_date": previous_date.isoformat(),
                        "shift_type_id": shift.id,
                        "shift_symbol": shift.symbol,
                        "restriction_type": "外部夜勤リーダー",
                        "reason": (
                            f"前日の{previous_date.isoformat()}は外部夜勤リーダーが登録済みです"
                        ),
                        "message": (
                            f"{employee.name} {target_date.isoformat()} {shift.symbol}: "
                            f"前日の{previous_date.isoformat()}は外部夜勤リーダーが登録されており、"
                            "本人のヤを配置できないため成立しません。"
                        ),
                        "suggestion": (
                            "外部夜勤リーダー名を削除して本人のヤを配置するか、ア希望を変更してください。"
                        ),
                    }
                )

    return issues


def fixed_sequence_constraint_issues(context: SchedulingContext) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for employee in context.employees:
        for target_date in context.dates:
            request = context.requests.get((employee.id, target_date))
            current_shift_id = (
                request.shift_type_id
                if request
                and request.request_type == RequestType.SHIFT
                and request.shift_type_id
                else context.fixed_assignments.get((employee.id, target_date))
            )
            if not current_shift_id:
                continue
            previous_date = target_date - timedelta(days=1)
            previous_request = context.requests.get((employee.id, previous_date))
            previous_shift_id = (
                previous_request.shift_type_id
                if previous_request
                and previous_request.request_type == RequestType.SHIFT
                and previous_request.shift_type_id
                else context.fixed_assignments.get((employee.id, previous_date))
            )
            if not previous_shift_id and previous_date < context.period.start_date:
                previous_assignment = context.previous_assignments.get(
                    (employee.id, previous_date)
                )
                previous_shift_id = (
                    previous_assignment.shift_type_id if previous_assignment else None
                )
            previous_shift = context.shifts_by_id.get(previous_shift_id or "")
            current_shift = context.shifts_by_id.get(current_shift_id)
            if (
                not previous_shift
                or not current_shift
                or not is_sequence_banned(
                    context,
                    employee.id,
                    previous_shift,
                    current_shift,
                )
            ):
                continue
            issues.append(
                {
                    "code": "FIXED_SEQUENCE_BAN_CONFLICT",
                    "severity": "ERROR",
                    "employee_id": employee.id,
                    "employee_name": employee.name,
                    "target_date": target_date.isoformat(),
                    "shift_type_id": current_shift.id,
                    "shift_symbol": current_shift.symbol,
                    "restriction_type": "前後勤務禁止",
                    "reason": (
                        f"{previous_shift.symbol}から{current_shift.symbol}への前後勤務禁止"
                    ),
                    "message": (
                        f"{employee.name} {previous_date.isoformat()}→{target_date.isoformat()}: "
                        f"{previous_shift.symbol}から{current_shift.symbol}への前後勤務禁止と競合しています。"
                    ),
                    "suggestion": "勤務希望または職員詳細の前後勤務禁止を確認してください。",
                }
            )
    return issues


def _days(units: int) -> str:
    return f"{units / 2:g}"


def fixed_holiday_units_by_employee(context: SchedulingContext) -> dict[str, int]:
    totals: dict[str, int] = defaultdict(int)
    shifts = context.shifts_by_id
    for (employee_id, _target_date), request in context.requests.items():
        if request.request_type == RequestType.OFF:
            totals[employee_id] += 2
        elif request.request_type == RequestType.SHIFT and request.shift_type_id:
            totals[employee_id] += shifts[request.shift_type_id].holiday_units
    return dict(totals)


def fixed_paid_leave_units_by_employee(context: SchedulingContext) -> dict[str, int]:
    totals: dict[str, int] = defaultdict(int)
    shifts = context.shifts_by_id
    for (employee_id, _target_date), request in context.requests.items():
        if request.request_type == RequestType.PAID_LEAVE:
            shift = shifts.get(request.shift_type_id or "")
            totals[employee_id] += shift.paid_leave_units if shift and shift.paid_leave_units else 2
        elif request.request_type == RequestType.SHIFT and request.shift_type_id:
            totals[employee_id] += shifts[request.shift_type_id].paid_leave_units
    return dict(totals)


def half_holiday_request_details(context: SchedulingContext) -> dict[str, list[dict[str, Any]]]:
    details: dict[str, list[dict[str, Any]]] = defaultdict(list)
    shifts = context.shifts_by_id
    for (employee_id, target_date), request in context.requests.items():
        if request.request_type != RequestType.SHIFT or not request.shift_type_id:
            continue
        shift = shifts.get(request.shift_type_id)
        if (
            not shift
            or shift.code not in AUTO_HALF_HOLIDAY_CODES
            or shift.holiday_units != 1
            or shift.paid_leave_units != 0
        ):
            continue
        details[employee_id].append(
            {
                "target_date": target_date.isoformat(),
                "shift_type_id": shift.id,
                "shift_symbol": shift.symbol,
            }
        )
    return details


def auto_half_holiday_candidates(context: SchedulingContext, employee: Employee) -> list[dict[str, Any]]:
    if not auto_half_holiday_limit(context, employee):
        return []
    candidates: list[dict[str, Any]] = []
    for target_date in context.dates:
        if not employee.is_available(target_date):
            continue
        if (employee.id, target_date) in context.requests:
            continue
        if (employee.id, target_date) in context.fixed_assignments:
            continue
        for shift in context.shifts:
            if (
                shift.code not in AUTO_HALF_HOLIDAY_CODES
                or shift.holiday_units != 1
                or shift.paid_leave_units != 0
                or not shift.active
            ):
                continue
            if not is_shift_allowed(context, employee, target_date, shift, phase=5):
                continue
            candidates.append(
                {
                    "target_date": target_date.isoformat(),
                    "shift_type_id": shift.id,
                    "shift_symbol": shift.symbol,
                }
            )
    return candidates


def requested_work_streak_issues(context: SchedulingContext) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    requested_work_dates: dict[str, set[date]] = defaultdict(set)
    shifts = context.shifts_by_id
    for (employee_id, target_date), request in context.requests.items():
        if request.request_type == RequestType.GENERIC_NIGHT:
            requested_work_dates[employee_id].add(target_date)
            continue
        if request.request_type != RequestType.SHIFT or not request.shift_type_id:
            continue
        shift = shifts.get(request.shift_type_id)
        if shift and shift.counts_as_work_day:
            requested_work_dates[employee_id].add(target_date)

    for employee in context.employees:
        dates = requested_work_dates.get(employee.id)
        if not dates:
            continue
        setting = context.settings[employee.id]
        max_consecutive = (
            setting.max_consecutive_days_override
            or employee.max_consecutive_days
            or context.period.default_max_consecutive_days
        )
        consecutive = 0
        streak_start: date | None = None
        cursor = context.period.start_date - timedelta(days=1)
        while True:
            previous = context.previous_assignments.get((employee.id, cursor))
            if not previous or not previous.shift_type.counts_as_work_day:
                break
            consecutive += 1
            streak_start = cursor
            cursor -= timedelta(days=1)
        for target_date in context.dates:
            if target_date in dates:
                if consecutive == 0:
                    streak_start = target_date
                consecutive += 1
                if consecutive > max_consecutive:
                    issues.append(
                        {
                            "code": "MAX_CONSECUTIVE_REQUEST_EXCEEDS_LIMIT",
                            "severity": "ERROR",
                            "employee_id": employee.id,
                            "employee_name": employee.name,
                            "start_date": (streak_start or target_date).isoformat(),
                            "end_date": target_date.isoformat(),
                            "consecutive_days": consecutive,
                            "max_consecutive_days": max_consecutive,
                            "message": (
                                f"{employee.name}の希望勤務が"
                                f"{(streak_start or target_date).isoformat()}〜{target_date.isoformat()}で"
                                f"最大連勤{max_consecutive}日を超えています。"
                            ),
                            "suggestion": (
                                "希望勤務を変更し、勤務日が最大連勤以内になるようにしてください。"
                            ),
                        }
                    )
                    break
            else:
                consecutive = 0
                streak_start = None
    return issues


def precheck_context(context: SchedulingContext) -> dict[str, list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    warnings = staffing_warnings(context)
    request_issues, ban_overrides = requested_shift_constraint_issues(context)
    issues.extend(request_issues)
    for issue in night_request_chain_issues(context):
        code = issue["code"]
        if code in {
            "START_POST_NIGHT_RECOVERY_CONFLICT", "NIGHT_DAY2_REQUEST_CONFLICT",
            "START_POST_NIGHT_WORK_REST_CONFLICT", "AFTER_NIGHT_WORK_DAY3_REQUEST_CONFLICT",
        }:
            day = date.fromisoformat(issue["conflict_date"])
            employee_id = issue["employee_id"]
            needs_previous = code in {
                "START_POST_NIGHT_WORK_REST_CONFLICT", "AFTER_NIGHT_WORK_DAY3_REQUEST_CONFLICT",
            }
            if requested_recovery_work(context, employee_id, day) and (
                not needs_previous or requested_recovery_work(context, employee_id, day - timedelta(days=1))
            ):
                label = _request_label(context, context.requests[employee_id, day])
                rule = "明け翌日出勤後の公休条件" if needs_previous else "明け翌日の休息条件"
                message = f"{issue['employee_name']} {day}の{label}は{rule}と競合します。勤務希望を優先します。"
                warnings.append({
                    **issue, "severity": "WARNING",
                    "message": message, "reason": message,
                    "suggestion": "勤務間の休息を確認してください。",
                })
                continue
        issues.append(issue)
    issues.extend(fixed_sequence_constraint_issues(context))
    warnings.extend(ban_overrides)
    fixed_holidays = fixed_holiday_units_by_employee(context)
    half_holidays = half_holiday_request_details(context)
    issues.extend(requested_work_streak_issues(context))

    for conflict in start_post_night_previous_final_conflicts(context):
        previous_label = conflict.get("previous_shift_symbol") or "勤務なし"
        issues.append(
            {
                "code": "START_POST_NIGHT_PREVIOUS_FINAL_CONFLICT",
                "severity": "ERROR",
                "employee_id": conflict["employee_id"],
                "employee_name": conflict["employee_name"],
                "target_date": conflict["target_date"].isoformat(),
                "shift_type_id": conflict["shift_type_id"],
                "previous_date": conflict["previous_date"].isoformat(),
                "message": (
                    f"{conflict['employee_name']}の{conflict['target_date'].isoformat()}の"
                    f"明け希望は、前月確定版の{conflict['previous_date'].isoformat()}が"
                    f"{previous_label}のため成立しません。"
                ),
                "suggestion": "前月確定版を確認するか、開始日の明け希望を変更してください。",
            }
        )

    for employee in context.employees:
        setting = context.settings[employee.id]
        fixed_units = fixed_holidays.get(employee.id, 0)
        half_holiday_count = len(half_holidays.get(employee.id, []))
        if half_holiday_count > MAX_HALF_HOLIDAY_ASSIGNMENTS:
            issues.append(
                {
                    "code": "HALF_HOLIDAY_LIMIT_EXCEEDED",
                    "severity": "ERROR",
                    "employee_id": employee.id,
                    "employee_name": employee.name,
                    "current_count": half_holiday_count,
                    "max_count": MAX_HALF_HOLIDAY_ASSIGNMENTS,
                    "half_holiday_requests": half_holidays[employee.id],
                    "message": (
                        f"{employee.name}の早/休・休/早が希望だけで{half_holiday_count}件あります。"
                        f"上限は合計{MAX_HALF_HOLIDAY_ASSIGNMENTS}件です。"
                    ),
                    "suggestion": (
                        f"早/休・休/早の希望を合計{MAX_HALF_HOLIDAY_ASSIGNMENTS}件以内にしてください。"
                    ),
                }
            )
        if (
            enforces_holiday_target(employee)
            and fixed_units > setting.holiday_target_units
        ):
            issues.append(
                {
                    "code": "FIXED_HOLIDAY_EXCEEDS_TARGET",
                    "severity": "ERROR",
                    "employee_id": employee.id,
                    "employee_name": employee.name,
                    "current_units": setting.holiday_target_units,
                    "required_units": fixed_units,
                    "current_days": fixed_units_to_days(setting.holiday_target_units),
                    "required_days": fixed_units_to_days(fixed_units),
                    "message": (
                        f"{employee.name}の固定公休が{_days(fixed_units)}日あり、"
                        f"職員別公休{_days(setting.holiday_target_units)}日を超えています。"
                    ),
                    "suggestion": f"職員別公休: {_days(fixed_units)}日へ変更",
                }
            )

    for employee in context.employees:
        if not enforces_holiday_target(employee):
            continue
        setting = context.settings[employee.id]
        fixed_units = fixed_holidays.get(employee.id, 0)
        if fixed_units > setting.holiday_target_units:
            continue
        if len(half_holidays.get(employee.id, [])) > MAX_HALF_HOLIDAY_ASSIGNMENTS:
            continue
        if fixed_units % 2 == setting.holiday_target_units % 2:
            continue
        if not half_holidays.get(employee.id):
            continue
        available_auto_count = MAX_HALF_HOLIDAY_ASSIGNMENTS - len(half_holidays[employee.id])
        if available_auto_count <= 0:
            issues.append(
                {
                    "code": "HALF_HOLIDAY_PARITY_MISMATCH",
                    "severity": "ERROR",
                    "employee_id": employee.id,
                    "employee_name": employee.name,
                    "current_units": setting.holiday_target_units,
                    "fixed_units": fixed_units,
                    "current_days": fixed_units_to_days(setting.holiday_target_units),
                    "fixed_days": fixed_units_to_days(fixed_units),
                    "half_holiday_requests": half_holidays[employee.id],
                    "message": (
                        f"{employee.name}の半日公休希望が{len(half_holidays[employee.id])}件あり、"
                        f"上限{MAX_HALF_HOLIDAY_ASSIGNMENTS}件のため自動追加で公休単位を調整できません。"
                    ),
                    "suggestion": (
                        "半日公休希望を減らすか、公休数と一致する希望へ変更してください。"
                    ),
                }
            )
            continue
        if not can_auto_half_holiday(context, employee):
            issues.append(
                {
                    "code": "HALF_HOLIDAY_AUTO_DISABLED",
                    "severity": "ERROR",
                    "employee_id": employee.id,
                    "employee_name": employee.name,
                    "current_units": setting.holiday_target_units,
                    "fixed_units": fixed_units,
                    "current_days": fixed_units_to_days(setting.holiday_target_units),
                    "fixed_days": fixed_units_to_days(fixed_units),
                    "half_holiday_requests": half_holidays[employee.id],
                    "message": (
                        f"{employee.name}は半日出勤の自動生成が許可されていないため、"
                        "公休0.5日分の不整合を自動補正できません。"
                    ),
                    "suggestion": (
                        "職員詳細で半日出勤の自動生成を許可するか、"
                        "早/休または休/早の希望を明示して公休単位を合わせてください。"
                    ),
                }
            )
            continue
        if not employee.can_auto_half_day and not auto_half_holiday_limit(context, employee):
            # Existing fixed half days already balance this period's holiday units.
            continue
        candidates = auto_half_holiday_candidates(context, employee)
        if candidates:
            warnings.append(
                {
                    "code": (
                        "HALF_HOLIDAY_AUTO_REST_AVAILABLE"
                        if employee.can_auto_half_day else "HALF_HOLIDAY_PERIOD_OVERRIDE"
                    ),
                    "severity": "WARNING",
                    "employee_id": employee.id,
                    "employee_name": employee.name,
                    "current_units": setting.holiday_target_units,
                    "fixed_units": fixed_units,
                    "current_days": fixed_units_to_days(setting.holiday_target_units),
                    "fixed_days": fixed_units_to_days(fixed_units),
                    "half_holiday_requests": half_holidays[employee.id],
                    "auto_half_holiday_candidates": candidates,
                    "message": (
                        f"{employee.name}の半日公休希望が{len(half_holidays[employee.id])}件あり、"
                        + (
                            "" if employee.can_auto_half_day else
                            f"{context.period.start_date.isoformat()}〜{context.period.end_date.isoformat()}"
                            "の期間だけ補完半日の自動配置を許可します。"
                        )
                        + "生成時に未希望セルへ 早/休 または 休/早 を最小数自動配置します。"
                    ),
                    "suggestion": "自動生成で半日公休を最小限追加します。",
                }
            )
            continue
        issues.append(
            {
                "code": "HALF_HOLIDAY_PARITY_MISMATCH",
                "severity": "ERROR",
                "employee_id": employee.id,
                "employee_name": employee.name,
                "current_units": setting.holiday_target_units,
                "fixed_units": fixed_units,
                "current_days": fixed_units_to_days(setting.holiday_target_units),
                "fixed_days": fixed_units_to_days(fixed_units),
                "half_holiday_requests": half_holidays[employee.id],
                "message": (
                    f"{employee.name}の半日公休希望が{len(half_holidays[employee.id])}件あり、"
                    f"公休{_days(setting.holiday_target_units)}日に合わせる補完半日を"
                    "配置できる未希望セルがありません。"
                    "希望日: " + "、".join(item["target_date"] for item in half_holidays[employee.id])
                ),
                "suggestion": "同じ職員に半日公休系希望をもう1件追加してください。",
            }
        )

    bounds = staffing_count_bounds(context)
    saturated = saturated_staffing(context, bounds)
    shifts_by_id = context.shifts_by_id
    required_nights = sum(
        count
        for (_, shift_id), (count, _) in bounds.items()
        if shifts_by_id[shift_id].category == ShiftCategory.NIGHT
    )
    requested_nights: dict[str, int] = defaultdict(int)
    blocked_nights: dict[str, int] = defaultdict(int)
    for (employee_id, day), request in context.requests.items():
        if day not in context.dates:
            continue
        shift = context.shifts_by_id.get(request.shift_type_id)
        if request.request_type == RequestType.GENERIC_NIGHT or (
            shift and shift.category == ShiftCategory.NIGHT
        ):
            requested_nights[employee_id] += 1
        elif request.request_type in {RequestType.OFF, RequestType.PAID_LEAVE} or shift:
            blocked_nights[employee_id] += 1

    # This is an upper bound. Night succession and other restrictions can lower it further.
    configured_total = night_max_total = 0
    for employee in context.employees:
        if not employee.can_work_night or employee.excluded_from_staffing_count:
            continue
        maximum = max(employee.night_max, requested_nights[employee.id])
        configured_total += maximum
        night_max_total += min(maximum, len(context.dates) - blocked_nights[employee.id])
    if required_nights and night_max_total < required_nights:
        issues.append(
            {
                "code": "NIGHT_MAX_TOTAL_SHORTAGE",
                "severity": "ERROR",
                "required_count": required_nights,
                "max_count": night_max_total,
                "message": (
                    f"必要な夜勤数{required_nights}回に対して、"
                    f"夜勤上限合計は{configured_total}回、希望を守ると最大{night_max_total}回です。"
                    f"少なくとも{required_nights - night_max_total}回不足しています。"
                ),
                "suggestion": f"夜勤に入れる職員の応援や配置を確認し、{required_nights}回分を確保してください。",
            }
        )
    elif required_nights and night_max_total == required_nights:
        warnings.append(
            {
                "code": "NIGHT_MAX_TOTAL_TIGHT",
                "severity": "WARNING",
                "required_count": required_nights,
                "max_count": night_max_total,
                "message": (
                    f"必要な夜勤数と希望を考慮した夜勤上限がどちらも{required_nights}回です。"
                    "1回も余裕がないため、他条件と組み合わさると生成が難しくなります。"
                ),
            }
        )

    for requirement in part_replacement_requirements(context):
        target_date = requirement.target_date
        shift_id = requirement.shift_type_id
        required_count = requirement.required_count
        shift = shifts_by_id.get(shift_id)
        if not shift or required_count <= 0:
            continue
        candidate_count = sum(
            1
            for employee in context.employees
            if not employee.excluded_from_staffing_count
            and employee_can_cover_part_replacement(employee, requirement.marker)
            and staffing_candidate(context, employee, target_date, shift, saturated)
        )
        if candidate_count < required_count:
            warnings.append(
                {
                    "code": "PART_REPLACEMENT_CANDIDATE_SHORTAGE",
                    "severity": "WARNING",
                    "target_date": target_date.isoformat(),
                    "shift_type_id": shift_id,
                    "required_count": required_count,
                    "candidate_count": candidate_count,
                    "message": (
                        f"{target_date.isoformat()}の③/④不在に対する遅F補充候補が不足しています。"
                        f"{required_count}名必要ですが、候補職員が{candidate_count}名です。"
                    ),
                }
            )

    for group in context.staffing_groups:
        if group.min_count <= 0:
            continue
        candidate_count = sum(
            any(
                staffing_candidate(context, employee, group.target_date, shifts_by_id[sid], saturated)
                for sid in group.member_shift_type_ids
            )
            for employee in context.employees
            if not employee.excluded_from_staffing_count
        )
        if candidate_count < group.min_count:
            warnings.append(
                {
                    "code": "STAFFING_GROUP_CANDIDATE_SHORTAGE",
                    "severity": "WARNING",
                    "rule_id": group.rule_id,
                    "target_date": group.target_date.isoformat(),
                    "required_count": group.min_count,
                    "candidate_count": candidate_count,
                    "message": (
                        f"{group.target_date.isoformat()} {group.name} は"
                        f"{group.min_count}名以上必要ですが、候補職員が{candidate_count}名です。"
                    ),
                }
            )

    return {
        "issues": issues,
        "warnings": warnings,
        "constraint_issues": [*issues, *ban_overrides],
        "ban_overrides": ban_overrides,
    }


def fixed_units_to_days(units: int) -> float:
    return units / 2


def precheck_period(session: Session, period_id: str) -> dict[str, Any]:
    ensure_period_employee_settings(session, period_id)
    context = load_context(session, period_id)
    result = precheck_context(context)
    return {
        **result,
        "suggestions": suggestions_from_precheck(result["issues"]),
    }


def suggestions_from_precheck(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fixed_holiday_issues = [
        issue for issue in issues if issue.get("code") == "FIXED_HOLIDAY_EXCEEDS_TARGET"
    ]
    suggestions: list[dict[str, Any]] = []
    if fixed_holiday_issues:
        suggestions.append(
            {
                "verified": True,
                "message": "固定公休数に合わせて職員別公休を変更すると、この矛盾は解消します。",
                "changes": [
                    {
                        "employee_id": issue["employee_id"],
                        "employee_name": issue["employee_name"],
                        "target_date": "",
                        "from": f"職員別公休: {_days(int(issue['current_units']))}日",
                        "to": f"職員別公休: {_days(int(issue['required_units']))}日へ変更",
                        "field": "holiday_target_units",
                        "to_units": issue["required_units"],
                    }
                    for issue in fixed_holiday_issues
                ],
            }
        )
    for issue in issues:
        if issue.get("code") == "HALF_HOLIDAY_PARITY_MISMATCH":
            suggestions.append(
                {
                    "verified": True,
                    "message": (
                        f"{issue['employee_name']}に 早/休 または 休/早 をもう1件追加すると、"
                        "公休0.5日単位の不整合を解消できます。"
                    ),
                    "changes": [
                        {
                            "employee_id": issue["employee_id"],
                            "employee_name": issue["employee_name"],
                            "target_date": "",
                            "from": "半日公休希望が奇数件",
                            "to": "早/休 または 休/早 を1件追加",
                            "field": "shift_request",
                        }
                    ],
                }
            )
        if issue.get("code") == "HALF_HOLIDAY_LIMIT_EXCEEDED":
            suggestions.append(
                {
                    "verified": True,
                    "message": (
                        f"{issue['employee_name']}の早/休・休/早を"
                        f"合計{issue['max_count']}件以内にしてください。"
                    ),
                    "changes": [
                        {
                            "employee_id": issue["employee_id"],
                            "employee_name": issue["employee_name"],
                            "target_date": "",
                            "from": f"早/休・休/早 {issue['current_count']}件",
                            "to": f"早/休・休/早 {issue['max_count']}件以内",
                            "field": "shift_request",
                        }
                    ],
                }
            )
        if issue.get("code") == "MAX_CONSECUTIVE_REQUEST_EXCEEDS_LIMIT":
            suggestions.append(
                {
                    "verified": True,
                    "message": (
                        f"{issue['employee_name']}の希望勤務が最大連勤"
                        f"{issue['max_consecutive_days']}日を超えています。"
                    ),
                    "changes": [
                        {
                            "employee_id": issue["employee_id"],
                            "employee_name": issue["employee_name"],
                            "target_date": issue["end_date"],
                            "from": (
                                f"{issue['start_date']}〜{issue['end_date']} "
                                f"{issue['consecutive_days']}連勤"
                            ),
                            "to": f"{issue['max_consecutive_days']}連勤以内に変更",
                            "field": "shift_request",
                        }
                    ],
                }
            )
        if issue.get("code") == "START_POST_NIGHT_PREVIOUS_FINAL_CONFLICT":
            suggestions.append(
                {
                    "verified": True,
                    "message": (
                        f"{issue['employee_name']}の開始日明け希望は前月確定版と矛盾しています。"
                        "前月確定版または希望を確認してください。"
                    ),
                    "changes": [
                        {
                            "employee_id": issue["employee_id"],
                            "employee_name": issue["employee_name"],
                            "target_date": issue["target_date"],
                            "from": "開始日 明け希望",
                            "to": "前月確定版と一致する希望へ変更",
                            "field": "shift_request",
                        }
                    ],
                }
            )
        if issue.get("code") == "NIGHT_MAX_TOTAL_SHORTAGE":
            suggestions.append(
                {
                    "verified": False,
                    "message": issue["suggestion"],
                    "changes": [
                        {
                            "employee_id": "",
                            "employee_name": "夜勤最大回数",
                            "target_date": "",
                            "from": f"合計: {issue['max_count']}回",
                            "to": f"合計: {issue['required_count']}回以上へ変更",
                            "field": "night_max",
                        }
                    ],
                }
            )
    return suggestions[:3]


def fixed_holiday_units_for_period(session: Session, period_id: str) -> dict[str, int]:
    shifts = {item.id: item for item in session.scalars(select(ShiftType)).all()}
    totals: dict[str, int] = defaultdict(int)
    requests = session.scalars(
        select(ShiftRequest).where(ShiftRequest.period_id == period_id)
    ).all()
    for request in requests:
        if request.request_type == RequestType.OFF:
            totals[request.employee_id] += 2
        elif request.request_type == RequestType.SHIFT and request.shift_type_id:
            totals[request.employee_id] += shifts[request.shift_type_id].holiday_units
    return dict(totals)


def fixed_paid_leave_units_for_period(session: Session, period_id: str) -> dict[str, int]:
    shifts = {item.id: item for item in session.scalars(select(ShiftType)).all()}
    totals: dict[str, int] = defaultdict(int)
    requests = session.scalars(
        select(ShiftRequest).where(ShiftRequest.period_id == period_id)
    ).all()
    for request in requests:
        if request.request_type == RequestType.PAID_LEAVE:
            shift = shifts.get(request.shift_type_id or "")
            totals[request.employee_id] += (
                shift.paid_leave_units if shift and shift.paid_leave_units else 2
            )
        elif request.request_type == RequestType.SHIFT and request.shift_type_id:
            totals[request.employee_id] += shifts[request.shift_type_id].paid_leave_units
    return dict(totals)


def adjust_period_holiday_targets_to_fixed_requests(
    session: Session, period_id: str
) -> list[dict[str, Any]]:
    session.flush()
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return []
    employees = {item.id: item for item in session.scalars(select(Employee)).all()}
    fixed_holidays = fixed_holiday_units_for_period(session, period_id)
    settings = session.scalars(
        select(PeriodEmployeeSetting).where(
            PeriodEmployeeSetting.period_id == period_id
        )
    ).all()
    adjustments: list[dict[str, Any]] = []
    for setting in settings:
        employee = employees.get(setting.employee_id)
        if employee and not enforces_holiday_target(employee):
            continue
        fixed_units = fixed_holidays.get(setting.employee_id, 0)
        if fixed_units <= setting.holiday_target_units:
            continue
        adjustments.append(
            {
                "employee_id": setting.employee_id,
                "employee_name": employee.name if employee else setting.employee_id,
                "from_units": setting.holiday_target_units,
                "to_units": fixed_units,
                "from_days": fixed_units_to_days(setting.holiday_target_units),
                "to_days": fixed_units_to_days(fixed_units),
            }
        )
        setting.holiday_target_units = fixed_units
        setting.holiday_overridden = True
    return adjustments


def adjust_period_paid_leave_targets_to_fixed_requests(
    session: Session, period_id: str
) -> list[dict[str, Any]]:
    session.flush()
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return []
    employees = {item.id: item for item in session.scalars(select(Employee)).all()}
    fixed_paid_leaves = fixed_paid_leave_units_for_period(session, period_id)
    settings = session.scalars(
        select(PeriodEmployeeSetting).where(
            PeriodEmployeeSetting.period_id == period_id
        )
    ).all()
    adjustments: list[dict[str, Any]] = []
    for setting in settings:
        fixed_units = fixed_paid_leaves.get(setting.employee_id, 0)
        if fixed_units <= setting.paid_leave_target_units:
            continue
        employee = employees.get(setting.employee_id)
        adjustments.append(
            {
                "employee_id": setting.employee_id,
                "employee_name": employee.name if employee else setting.employee_id,
                "from_units": setting.paid_leave_target_units,
                "to_units": fixed_units,
                "from_days": fixed_units_to_days(setting.paid_leave_target_units),
                "to_days": fixed_units_to_days(fixed_units),
            }
        )
        setting.paid_leave_target_units = fixed_units
    return adjustments
