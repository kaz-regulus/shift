from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from shift_planner.db import get_session
from shift_planner.domain import AssignmentSource, EmploymentType, RequestType, ShiftCategory
from shift_planner.models import ScheduleVersion
from shift_planner.services.half_day_policy import (
    AUTO_HALF_HOLIDAY_CODES,
    MAX_HALF_HOLIDAY_ASSIGNMENTS,
    auto_half_holiday_limit,
)
from shift_planner.services.holiday_policy import enforces_holiday_target
from shift_planner.services.request_day_shifts import (
    is_full_time_request_day_allowed_by_default,
    is_weekday_default_shift_request,
)
from shift_planner.services.request_staffing import request_only_staffing_minimums
from shift_planner.services.restrictions import (
    is_explicit_shift_request,
    is_sequence_banned,
    is_shift_allowed,
    shift_restriction_reasons,
)
from shift_planner.services.scheduling_context import (
    SchedulingInputError,
    employee_can_cover_part_replacement,
    load_context,
    part_replacement_additions,
    part_replacement_sources,
    protected_non_work_shift_ids_by_date,
    start_post_night_requests,
)
from shift_planner.services.shift_helpers import is_extra_early_shift
from shift_planner.services.staffing_overrides import fixed_staffing, schedule_warnings


def _group_credited_shift_ids_by_date(context: Any) -> dict[date, set[str]]:
    shifts = context.shifts_by_id
    credited_by_date: dict[date, set[str]] = defaultdict(set)
    for group in context.staffing_groups:
        for shift_id in group.member_shift_type_ids:
            credited_id = shifts[shift_id].credited_shift_id()
            if credited_id:
                credited_by_date[group.target_date].add(credited_id)
    return credited_by_date


def validate_assignment_map(
    context: Any,
    assignments: dict[tuple[str, date], str],
    extra_early: set[tuple[str, date]] | None = None,
    assignment_sources: dict[tuple[str, date], AssignmentSource] | None = None,
    allowed_staffing_group_shortfalls: dict[tuple[str, date], int] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    extra_early = extra_early or set()
    assignment_sources = assignment_sources or {}
    allowed_staffing_group_shortfalls = allowed_staffing_group_shortfalls or {}
    errors: list[str] = []
    warnings: list[dict[str, Any]] = []
    shifts = context.shifts_by_id
    employees_by_id = {employee.id: employee for employee in context.employees}
    rest_shift = next(
        (
            shift
            for shift in context.shifts
            if shift.code in {"REST", "SHIFT_REST"} or shift.category == ShiftCategory.REST
        ),
        None,
    )
    paid_shift = next(
        (
            shift
            for shift in context.shifts
            if shift.code in {"PAID", "SHIFT_PAID_LEAVE"}
            or shift.category == ShiftCategory.PAID_LEAVE
        ),
        None,
    )
    unknown_shift_ids = sorted({shift_id for shift_id in assignments.values() if shift_id not in shifts})
    for shift_id in unknown_shift_ids:
        errors.append(f"存在しない勤務区分が割当に残っています: {shift_id}")
    if unknown_shift_ids:
        assignments = {
            key: shift_id for key, shift_id in assignments.items() if shift_id in shifts
        }
    boundary_post_nights: dict[tuple[str, date], str] = {}
    for employee in context.employees:
        previous = context.previous_assignments.get(
            (employee.id, context.period.start_date - timedelta(days=1))
        )
        if previous and previous.shift_type.category == ShiftCategory.NIGHT:
            successor_id = previous.shift_type.successor_day1_id
            if successor_id:
                boundary_post_nights[(employee.id, context.period.start_date)] = successor_id
    if not context.has_previous_final_version:
        boundary_post_nights.update(start_post_night_requests(context))

    for employee in context.employees:
        employee_assignments = {
            target_date: assignments[(employee.id, target_date)]
            for target_date in context.dates
            if employee.is_available(target_date)
            and (employee.id, target_date) in assignments
        }
        expected_days = sum(employee.is_available(target_date) for target_date in context.dates)
        if len(employee_assignments) != expected_days:
            errors.append(f"{employee.name}の日別勤務が不足しています")
            continue
        setting = context.settings[employee.id]
        holiday_units = 0
        for target_date, shift_id in employee_assignments.items():
            shift = shifts[shift_id]
            holiday_units += shift.holiday_units
            if (employee.id, target_date) in extra_early and not is_extra_early_shift(shift):
                holiday_units += 2
        holiday_target_units = context.holiday_target_overrides.get(
            employee.id,
            setting.holiday_target_units,
        )
        if (
            enforces_holiday_target(employee)
            and holiday_units != holiday_target_units
        ):
            errors.append(
                f"{employee.name}の公休数が{holiday_units / 2:g}日で、設定"
                f"{holiday_target_units / 2:g}日と一致しません"
            )
        paid_units = sum(
            shifts[shift_id].paid_leave_units for shift_id in employee_assignments.values()
        )
        if paid_units < setting.paid_leave_target_units:
            warnings.append(
                {
                    "code": "PAID_LEAVE_SHORTFALL",
                    "message": (
                        f"{employee.name}の自動有休が目標より"
                        f"{(setting.paid_leave_target_units - paid_units) / 2:g}日不足しています"
                    ),
                    "employee_id": employee.id,
                    "details": {
                        "target_units": setting.paid_leave_target_units,
                        "actual_units": paid_units,
                    },
                }
            )
        night_count = sum(
            shifts[shift_id].category == ShiftCategory.NIGHT
            for shift_id in employee_assignments.values()
        )
        requested_nights = sum(
            1
            for (employee_id, _), item in context.requests.items()
            if employee_id == employee.id
            and (
                item.request_type == RequestType.GENERIC_NIGHT
                or (
                    item.shift_type_id
                    and shifts[item.shift_type_id].category == ShiftCategory.NIGHT
                )
            )
        )
        if night_count > max(employee.night_max, requested_nights):
            errors.append(f"{employee.name}の夜勤回数が最大値を超えています")
        elif night_count > employee.night_max:
            warnings.append(
                {
                    "code": "REQUESTED_NIGHT_MAX_EXCESS",
                    "message": f"{employee.name}が夜勤希望により最大回数を超えています",
                    "employee_id": employee.id,
                    "details": {"maximum": employee.night_max, "actual": night_count},
                }
            )
        if night_count < employee.night_min:
            warnings.append(
                {
                    "code": "NIGHT_MIN_SHORTFALL",
                    "message": f"{employee.name}の夜勤回数が最低目安を下回っています",
                    "employee_id": employee.id,
                    "details": {"minimum": employee.night_min, "actual": night_count},
                }
            )

        extra_early_count = sum(
            1
            for target_date, shift_id in employee_assignments.items()
            if is_extra_early_shift(shifts[shift_id])
            or (employee.id, target_date) in extra_early
        )
        if extra_early_count and not employee.can_extra_early:
            errors.append(f"{employee.name}はバイト早出不可です")
        if extra_early_count > employee.extra_early_max:
            errors.append(
                f"{employee.name}のバイト早出が{extra_early_count}件あり、"
                f"上限{employee.extra_early_max}件を超えています"
            )

        for target_date, shift_id in employee_assignments.items():
            shift = shifts[shift_id]
            if shift.is_night_leader and target_date in context.external_leaders:
                errors.append(f"{employee.name} {target_date} {shift.symbol}：外部夜勤リーダーと重複しています")
            request_item = context.requests.get((employee.id, target_date))
            explicit_request = is_explicit_shift_request(request_item, shift_id)
            pattern = context.part_patterns.get((employee.id, target_date.weekday()))
            part_weekly_default = (
                is_weekday_default_shift_request(request_item, shift_id)
                or (
                    pattern is not None
                    and (employee.id, target_date) not in context.part_default_suppressions
                    and pattern.shift_type_id == shift_id
                )
            )
            if (
                shift.request_only
                and not explicit_request
                and not part_weekly_default
                and not is_full_time_request_day_allowed_by_default(
                    context, employee, shift
                )
            ):
                errors.append(
                    f"{employee.name}の{target_date.isoformat()}に希望時のみ勤務が希望なしで配置されています"
                )
            if (
                shift.category != ShiftCategory.ABSENCE
                and not is_shift_allowed(
                    context,
                    employee,
                    target_date,
                    shift,
                    phase=5,
                    request_mode=explicit_request,
                    ignore_employee_bans=explicit_request,
                    ignore_floor_restriction=explicit_request,
                )
            ):
                reasons = shift_restriction_reasons(
                    context,
                    employee,
                    target_date,
                    shift,
                    phase=5,
                    request_mode=explicit_request,
                    ignore_employee_bans=explicit_request,
                    ignore_floor_restriction=explicit_request,
                )
                reason_text = "、".join(item.reason for item in reasons) or "現在の配置条件"
                errors.append(
                    f"{employee.name} {target_date.isoformat()} {shift.symbol}: "
                    f"{reason_text}と競合しています"
                )

        ordered_dates = sorted(employee_assignments)
        for previous_date, next_date in zip(ordered_dates, ordered_dates[1:], strict=False):
            if next_date != previous_date + timedelta(days=1):
                continue
            previous_shift_id = employee_assignments[previous_date]
            next_shift_id = employee_assignments[next_date]
            if is_sequence_banned(
                context,
                employee.id,
                shifts[previous_shift_id],
                shifts[next_shift_id],
            ):
                errors.append(
                    f"{employee.name} {previous_date.isoformat()}→{next_date.isoformat()}: "
                    f"{shifts[previous_shift_id].symbol}から{shifts[next_shift_id].symbol}への"
                    "前後勤務禁止と競合しています"
                )

        for target_date, shift_id in employee_assignments.items():
            shift = shifts[shift_id]
            if shift.category != ShiftCategory.POST_NIGHT:
                continue
            if boundary_post_nights.get((employee.id, target_date)) == shift_id:
                continue
            previous_shift_id = employee_assignments.get(target_date - timedelta(days=1))
            previous_shift = shifts.get(previous_shift_id) if previous_shift_id else None
            if (
                not previous_shift
                or previous_shift.category != ShiftCategory.NIGHT
                or previous_shift.successor_day1_id != shift.id
            ):
                errors.append(
                    f"{employee.name}の{target_date.isoformat()}の明け勤務に対応する前日夜勤がありません"
                )

        max_consecutive = (
            setting.max_consecutive_days_override
            or employee.max_consecutive_days
            or context.period.default_max_consecutive_days
        )
        consecutive = 0
        streak_start: date | None = None
        for target_date in context.dates:
            shift = shifts[employee_assignments[target_date]]
            if shift.counts_as_work_day:
                if consecutive == 0:
                    streak_start = target_date
                consecutive += 1
                if consecutive > max_consecutive:
                    errors.append(
                        f"{employee.name}の{(streak_start or target_date).isoformat()}から"
                        f"{target_date.isoformat()}までが最大連勤{max_consecutive}日を超えています"
                    )
            else:
                consecutive = 0
                streak_start = None

        half_holiday_count = sum(
            1
            for shift_id in employee_assignments.values()
            if shifts[shift_id].code in AUTO_HALF_HOLIDAY_CODES
            and shifts[shift_id].holiday_units == 1
            and shifts[shift_id].paid_leave_units == 0
        )
        if half_holiday_count > MAX_HALF_HOLIDAY_ASSIGNMENTS:
            errors.append(
                f"{employee.name}の早/休・休/早が{half_holiday_count}件あります。"
                f"上限は{MAX_HALF_HOLIDAY_ASSIGNMENTS}件です"
            )
        if not employee.can_auto_half_day:
            auto_half_dates = []
            for target_date, shift_id in employee_assignments.items():
                shift = shifts[shift_id]
                source = assignment_sources.get((employee.id, target_date))
                if (
                    shift.code in AUTO_HALF_HOLIDAY_CODES
                    and shift.holiday_units == 1
                    and shift.paid_leave_units == 0
                    and source not in {
                        AssignmentSource.REQUEST,
                        AssignmentSource.MANUAL,
                        AssignmentSource.FIXED,
                    }
                    and not is_explicit_shift_request(
                        context.requests.get((employee.id, target_date)), shift_id
                    )
                    and context.fixed_assignments.get((employee.id, target_date)) != shift_id
                ):
                    auto_half_dates.append(target_date)
            if len(auto_half_dates) > auto_half_holiday_limit(context, employee):
                for target_date in auto_half_dates:
                    errors.append(
                        f"{employee.name}の{target_date.isoformat()}に許可範囲外の半日出勤が自動配置されています"
                    )

        if employee.employment_type == EmploymentType.FULL_TIME:
            protected_non_work_by_date = (
                protected_non_work_shift_ids_by_date(
                    context,
                    employee.id,
                    rest_shift_id=rest_shift.id,
                    paid_shift_id=paid_shift.id,
                )
                if rest_shift and paid_shift
                else {}
            )
            for target_date, shift_id in employee_assignments.items():
                source = assignment_sources.get((employee.id, target_date))
                shift = shifts[shift_id]
                if (
                    source
                    and source not in {AssignmentSource.GENERATED, AssignmentSource.RELAXATION}
                    and not shift.counts_as_work_day
                    and shift.category != ShiftCategory.ABSENCE
                ):
                    protected_non_work_by_date.setdefault(target_date, set()).add(shift_id)

            non_work_dates: list[date] = []
            for target_date in context.dates:
                shift = shifts[employee_assignments[target_date]]
                if shift.category == ShiftCategory.ABSENCE:
                    non_work_dates = []
                elif not shift.counts_as_work_day:
                    non_work_dates.append(target_date)
                    if len(non_work_dates) >= 3:
                        window = non_work_dates[-3:]
                        has_generated_non_work = any(
                            employee_assignments[day]
                            not in protected_non_work_by_date.get(day, set())
                            for day in window
                        )
                        if has_generated_non_work:
                            errors.append(
                                f"{employee.name}の{window[0].isoformat()}から"
                                f"{window[-1].isoformat()}までが自動生成を含む3連休以上です。"
                                "自動生成で作る連休は2日までにしてください"
                            )
                else:
                    non_work_dates = []

        for target_date, shift_id in employee_assignments.items():
            shift = shifts[shift_id]
            if shift.category != ShiftCategory.NIGHT:
                continue
            day1 = target_date + timedelta(days=1)
            day2 = target_date + timedelta(days=2)
            day3 = target_date + timedelta(days=3)
            if (
                day1 in employee_assignments
                and shift.successor_day1_id
                and employee_assignments[day1] != shift.successor_day1_id
            ):
                errors.append(f"{employee.name}の{day1.isoformat()}が正しい明け勤務ではありません")
            if day2 in employee_assignments:
                day2_shift = shifts[employee_assignments[day2]]
                if day2_shift.category in {ShiftCategory.REST, ShiftCategory.PAID_LEAVE}:
                    continue
                request_item = context.requests.get((employee.id, day2))
                allowed_requested = (
                    employee.can_after_night_work
                    and request_item is not None
                    and request_item.request_type == RequestType.SHIFT
                    and day2_shift.category
                    in {ShiftCategory.EARLY, ShiftCategory.DAY, ShiftCategory.LATE}
                )
                allowed_relief = (
                    employee.can_after_night_work
                    and day2_shift.category == ShiftCategory.EARLY
                )
                if not (allowed_requested or allowed_relief):
                    errors.append(f"{employee.name}の夜勤後休息が不正です")
                elif (
                    day3 in employee_assignments
                    and shifts[employee_assignments[day3]].category != ShiftCategory.REST
                ):
                    errors.append(f"{employee.name}の明け出勤後が公休ではありません")

        previous_night = context.previous_assignments.get(
            (employee.id, context.period.start_date - timedelta(days=2))
        )
        start_shift = shifts.get(employee_assignments.get(context.period.start_date))
        if (
            previous_night
            and previous_night.shift_type.category == ShiftCategory.NIGHT
            and start_shift
            and start_shift.category not in {ShiftCategory.REST, ShiftCategory.PAID_LEAVE}
        ):
            errors.append(
                f"{employee.name} {context.period.start_date.isoformat()}: "
                "前期間の夜勤2日後は公休または有休が必要です"
            )

        boundary_shift_id = boundary_post_nights.get((employee.id, context.period.start_date))
        if boundary_shift_id and employee_assignments.get(context.period.start_date) == boundary_shift_id:
            day2 = context.period.start_date + timedelta(days=1)
            day3 = context.period.start_date + timedelta(days=2)
            if day2 in employee_assignments:
                day2_shift = shifts[employee_assignments[day2]]
                if day2_shift.category not in {ShiftCategory.REST, ShiftCategory.PAID_LEAVE}:
                    request_item = context.requests.get((employee.id, day2))
                    allowed_requested = (
                        employee.can_after_night_work
                        and request_item is not None
                        and request_item.request_type == RequestType.SHIFT
                        and day2_shift.category
                        in {ShiftCategory.EARLY, ShiftCategory.DAY, ShiftCategory.LATE}
                    )
                    allowed_relief = (
                        employee.can_after_night_work
                        and day2_shift.category == ShiftCategory.EARLY
                    )
                    if not (allowed_requested or allowed_relief):
                        errors.append(f"{employee.name}の明け翌日の勤務が不正です")
                    elif (
                        day3 in employee_assignments
                        and shifts[employee_assignments[day3]].category != ShiftCategory.REST
                    ):
                        errors.append(f"{employee.name}の明け出勤後が公休ではありません")

    warnings.extend(schedule_warnings(context))
    fixed = fixed_staffing(context)
    exceptions = context.staffing_exceptions
    for key in context.manual_fixed_assignments:
        if key in context.fixed_assignments and assignments.get(key) != context.fixed_assignments[key]:
            employee_id, target_date = key
            employee = employees_by_id.get(employee_id)
            errors.append(
                f"{employee.name if employee else employee_id} {target_date.isoformat()}: "
                "手動固定が反映されていません"
            )

    actual_staffing: dict[tuple[date, str], int] = defaultdict(int)
    for (employee_id, target_date), shift_id in assignments.items():
        employee = employees_by_id.get(employee_id)
        credited_id = shifts[shift_id].credited_shift_id()
        key = (employee_id, target_date)
        if exceptions.get((target_date, credited_id or shift_id), 0) is None:
            request = context.requests.get(key)
            pattern = context.part_patterns.get((employee_id, target_date.weekday()))
            manual = (
                key in context.manual_fixed_assignments
                and context.fixed_assignments.get(key) == shift_id
            )
            default = (
                request is None and employee is not None
                and employee.employment_type == EmploymentType.PART_TIME
                and key not in context.part_default_suppressions
                and pattern is not None and pattern.shift_type_id == shift_id
            )
            requested = (
                request is not None and request.request_type == RequestType.SHIFT
                and request.shift_type_id == shift_id
                and request.source in {"UI", "EXCEL", "PART_DEFAULT", "WEEKLY_DEFAULT"}
            )
            if not (manual or default or requested):
                errors.append(
                    f"{target_date.isoformat()} {employee.name if employee else employee_id}: "
                    f"無効な勤務区分「{shifts[shift_id].symbol}」が自動配置されています"
                )
        if not employee or employee.excluded_from_staffing_count:
            continue
        if credited_id:
            actual_staffing[(target_date, credited_id)] += 1
    replacement_additions = part_replacement_additions(context)
    request_only_minimums = request_only_staffing_minimums(context)
    group_credited_shift_ids = _group_credited_shift_ids_by_date(context)
    credited_shift_ids = {
        credited_id
        for shift in context.shifts
        if (credited_id := shift.credited_shift_id()) is not None
    }
    flexible_credited_shift_ids = {
        credited_id
        for shift in context.shifts
        if shift.allow_without_staffing_rule
        and (credited_id := shift.credited_shift_id()) is not None
    }
    for target_date in context.dates:
        for shift_id in credited_shift_ids:
            staffing_key = (target_date, shift_id)
            explicit_exact_rule = staffing_key in context.staffing or staffing_key in exceptions
            if staffing_key in exceptions:
                required = exceptions[staffing_key] or 0
            else:
                required = context.staffing.get(staffing_key, 0)
                required += replacement_additions.get(staffing_key, 0)
                if not explicit_exact_rule:
                    required = max(required, request_only_minimums.get(staffing_key, 0))
            actual = actual_staffing.get(staffing_key, 0)
            if not explicit_exact_rule and (
                shift_id in group_credited_shift_ids.get(target_date, set())
                or shift_id in flexible_credited_shift_ids
            ):
                if actual < required:
                    errors.append(
                        f"{target_date.isoformat()}の勤務区分{shift_id}は"
                        f"{required}名以上必要ですが、実配置は{actual}名です"
                    )
                continue
            required = max(required, len(fixed.get(staffing_key, {})))
            if actual != required:
                errors.append(
                    f"{target_date.isoformat()}の勤務区分{shift_id}が必要"
                    f"{required}名、実配置{actual}名です"
                )

    missing: dict[tuple[date, str], set[str]] = defaultdict(set)
    for source in part_replacement_sources(context):
        missing[(source.target_date, source.replacement_shift_type_id)].add(source.marker)
    for (target_date, relief_id), markers in missing.items():
        credited_id = shifts[relief_id].credited_shift_id() or relief_id
        count = exceptions.get((target_date, credited_id), len(markers))
        if count is None:
            continue
        candidates = [
            employee for employee in context.employees
            if not employee.excluded_from_staffing_count
            and assignments.get((employee.id, target_date)) == relief_id
        ]
        # 1名指定だけは両階のどちらかを補充すればよい。
        slots = [markers] if count == 1 else [{marker} for marker in sorted(markers)]
        eligible = [
            {employee.id for employee in candidates
             if any(employee_can_cover_part_replacement(employee, marker) for marker in slot)}
            for slot in slots
        ]
        # 共通職員1名を両階の枠に二重計上しない。
        covered = min(sum(bool(ids) for ids in eligible), len(set().union(*eligible)))
        if covered < len(slots):
            errors.append(
                f"{target_date.isoformat()}の③/④不在に対する遅F補充は"
                f"{len(slots)}名必要ですが、該当階＋共通職員の配置は"
                f"{covered}名です。必要人数・職員の所属階を確認してください"
            )

    for group in context.staffing_groups:
        actual = sum(
            target_date == group.target_date and shift_id in group.member_shift_type_ids
            for (employee_id, target_date), shift_id in assignments.items()
            if employee_id in employees_by_id
            and not employees_by_id[employee_id].excluded_from_staffing_count
        )
        if actual < group.min_count:
            shortage = group.min_count - actual
            if allowed_staffing_group_shortfalls.get((group.rule_id, group.target_date), 0) >= shortage:
                continue
            errors.append(
                f"{group.target_date.isoformat()}の勤務グループ「{group.name}」は"
                f"{group.min_count}名以上必要ですが、実配置は{actual}名です"
            )

    for (employee_id, target_date), request_item in context.requests.items():
        actual_shift_id = assignments.get((employee_id, target_date))
        employee = employees_by_id.get(employee_id)
        employee_name = employee.name if employee else employee_id
        if not actual_shift_id:
            errors.append(
                f"{employee_name} {target_date.isoformat()}: 希望が割り当てられていません"
            )
            continue
        actual_shift = shifts[actual_shift_id]
        if request_item.request_type == RequestType.OFF and actual_shift.category != ShiftCategory.REST:
            errors.append(f"{employee_name} {target_date.isoformat()} 休: 希望休が反映されていません")
        elif (
            request_item.request_type == RequestType.PAID_LEAVE
            and actual_shift.paid_leave_units == 0
        ):
            errors.append(f"{employee_name} {target_date.isoformat()} 有休: 希望有休が反映されていません")
        elif (
            request_item.request_type == RequestType.SHIFT
            and actual_shift_id != request_item.shift_type_id
        ):
            requested_shift = shifts.get(request_item.shift_type_id or "")
            requested_symbol = requested_shift.symbol if requested_shift else request_item.shift_type_id
            errors.append(
                f"{employee_name} {target_date.isoformat()} {requested_symbol}: "
                "希望勤務が反映されていません"
            )
        elif (
            request_item.request_type == RequestType.GENERIC_NIGHT
            and actual_shift.category != ShiftCategory.NIGHT
        ):
            errors.append(f"{employee_name} {target_date.isoformat()} 夜: 夜勤希望が反映されていません")
    return errors, warnings


def validate_version(version_id: str) -> list[str]:
    session = get_session()
    version = session.scalar(
        select(ScheduleVersion)
        .where(ScheduleVersion.id == version_id)
        .options(selectinload(ScheduleVersion.assignments))
    )
    if not version:
        return ["シフト版が見つかりません"]
    return review_version(version)[0]


def review_version(version: ScheduleVersion) -> tuple[list[str], list[dict[str, str]] | None]:
    from shift_planner.services.conditions import compare_conditions

    try:
        context = load_context(get_session(), version.period_id)
    except SchedulingInputError as error:
        return error.messages, compare_conditions(version.condition_snapshot, error.condition_snapshot)
    changes = compare_conditions(version.condition_snapshot, context.condition_snapshot)
    # 局所再生成の一時固定も source=FIXED になるため、保存された手動固定のみ復元する。
    context.fixed_assignments = {
        (item.employee_id, item.target_date): item.shift_type_id
        for item in version.assignments
        if item.is_manual_fixed
    }
    context.manual_fixed_assignments = set(context.fixed_assignments)
    employees = {item.id for item in context.employees}
    shifts = context.shifts_by_id
    invalid = [
        f"{item.target_date} {item.symbol_snapshot}: 現在の対象職員または勤務区分に含まれません"
        for item in version.assignments
        if item.employee_id not in employees or item.shift_type_id not in shifts
    ]
    if invalid:
        return invalid, changes
    assignments = {
        (item.employee_id, item.target_date): item.shift_type_id
        for item in version.assignments
    }
    assignment_sources = {
        (item.employee_id, item.target_date): item.source
        for item in version.assignments
    }
    extras = {
        (item.employee_id, item.target_date)
        for item in version.assignments
        if item.is_extra_early
    }
    errors, _ = validate_assignment_map(context, assignments, extras, assignment_sources)
    return errors, changes
