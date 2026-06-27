from __future__ import annotations

import time
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from shift_planner.db import get_session
from shift_planner.domain import (
    AssignmentSource,
    EmploymentType,
    Floor,
    RequestType,
    ShiftCategory,
    SolverStatus,
    VersionStatus,
)
from shift_planner.models import Assignment, ScheduleVersion, ScheduleWarning, ShiftType
from shift_planner.schemas import AbsencePayload, EditVersionPayload, LocalRegeneratePayload
from shift_planner.services.scheduling_context import SchedulingInputError, load_context
from shift_planner.services.seed import ensure_system_shift_types
from shift_planner.services.solver import generate_schedule
from shift_planner.services.restrictions import is_shift_allowed
from shift_planner.services.request_day_shifts import (
    is_full_time_request_day_allowed_by_default,
    is_request_day_shift_allowed,
)
from shift_planner.services.shift_helpers import is_extra_early_shift
from shift_planner.services.validator import validate_version


ABSENCE_FAILURE_MESSAGE = (
    "\u6b20\u52e4\u88dc\u5145\u3092\u5b9f\u884c\u3067\u304d\u307e\u305b\u3093\u3002"
    "\u8868\u793a\u3055\u308c\u305f\u8a66\u884c\u7d50\u679c\u3092\u78ba\u8a8d\u3057\u3066\u304f\u3060\u3055\u3044\u3002"
)


def _result_message(result: dict[str, Any]) -> str:
    if isinstance(result.get("message"), str) and result["message"]:
        return str(result["message"])
    errors = result.get("errors")
    if isinstance(errors, list) and errors:
        return " / ".join(str(item) for item in errors)
    if isinstance(result.get("error"), str) and result["error"]:
        return str(result["error"])
    return "条件を満たす勤務表を生成できませんでした。"


def _absence_attempt(
    label: str,
    start_date: date,
    end_date: date,
    result: dict[str, Any],
) -> dict[str, Any]:
    return {
        "label": label,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "status": str(result.get("status", "UNKNOWN")),
        "message": _result_message(result),
    }


def _absence_recalculation_windows(
    period_end: date,
    start_date: date,
    minimal_dates: set[date],
) -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []
    seen: set[frozenset[date]] = set()

    def add_window(label: str, dates: set[date]) -> None:
        key = frozenset(dates)
        if not dates or key in seen:
            return
        seen.add(key)
        windows.append(
            {
                "label": label,
                "dates": dates,
                "start_date": min(dates),
                "end_date": max(dates),
            }
        )

    add_window("最小範囲", minimal_dates)
    add_window("開始日以降", set(_date_range(start_date, period_end)) | minimal_dates)
    return windows


def _absence_windows(
    source: ScheduleVersion,
    target_date: date,
    *,
    is_night: bool,
) -> list[tuple[str, date, date]]:
    period_start = source.period.start_date
    period_end = source.period.end_date
    base_start = target_date
    base_end = target_date + timedelta(days=3) if is_night else target_date
    base_start = max(period_start, base_start)
    base_end = min(period_end, base_end)
    labels = [
        (0, "夜勤欠勤範囲" if is_night else "欠勤日だけ"),
        (1, "±1日"),
        (3, "±3日"),
        (7, "±7日"),
    ]
    windows: list[tuple[str, date, date]] = []
    seen: set[tuple[date, date]] = set()
    for days, label in labels:
        start = max(period_start, base_start - timedelta(days=days))
        end = min(period_end, base_end + timedelta(days=days))
        key = (start, end)
        if key not in seen:
            windows.append((label, start, end))
            seen.add(key)
    full_key = (period_start, period_end)
    if full_key not in seen:
        windows.append(("全期間", period_start, period_end))
    return windows


def _absence_fixed_assignments(
    source: ScheduleVersion,
    payload: AbsencePayload,
    absence_shift: ShiftType,
    start_date: date,
    end_date: date,
) -> dict[tuple[str, date], str]:
    fixed: dict[tuple[str, date], str] = {}
    for assignment in source.assignments:
        key = (assignment.employee_id, assignment.target_date)
        if key == (payload.employee_id, payload.target_date):
            fixed[key] = absence_shift.id
        elif (
            assignment.target_date < start_date
            or assignment.target_date > end_date
            or assignment.is_manual_fixed
        ):
            fixed[key] = assignment.shift_type_id
    return fixed


def _absence_range(payload: AbsencePayload) -> tuple[date, date]:
    if payload.start_date is None or payload.end_date is None:
        if payload.target_date is None:
            raise ValueError("欠勤期間が指定されていません")
        return payload.target_date, payload.target_date
    return payload.start_date, payload.end_date


def _date_range(start_date: date, end_date: date) -> list[date]:
    return [
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
    ]


def _absence_shift(session) -> ShiftType:
    absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
    if not absence_shift:
        absence_shift = session.scalar(
            select(ShiftType).where(ShiftType.category == ShiftCategory.ABSENCE)
        )
    if not absence_shift:
        absence_shift = ensure_system_shift_types(session)
    return absence_shift


def _candidate_can_cover(context, employee, target_date: date, shift: ShiftType, phase: int) -> bool:
    if shift.category == ShiftCategory.ABSENCE or shift.request_only:
        return False
    if not employee.is_available(target_date):
        return False
    return is_shift_allowed(context, employee, target_date, shift, phase=phase)


def _absence_cover_items(
    context,
    payload: AbsencePayload,
    range_dates: list[date],
    original_assignments: dict[tuple[str, date], Assignment],
) -> list[tuple[date, ShiftType]]:
    return [
        (target_date, shift)
        for target_date in range_dates
        if (assignment := original_assignments.get((payload.employee_id, target_date)))
        and (shift := context.shifts_by_id.get(assignment.shift_type_id)) is not None
        and shift.counts_as_work_day
        and shift.category
        not in {
            ShiftCategory.POST_NIGHT,
            ShiftCategory.REST,
            ShiftCategory.PAID_LEAVE,
            ShiftCategory.ABSENCE,
        }
    ]


def _absence_candidate_stages(
    source: ScheduleVersion,
    payload: AbsencePayload,
    range_dates: list[date],
    original_assignments: dict[tuple[str, date], Assignment],
) -> list[tuple[str, set[str]]]:
    session = get_session()
    try:
        context = load_context(session, source.period_id)
    except SchedulingInputError:
        return [("欠勤者のみ", {payload.employee_id})]
    employees_by_id = {employee.id: employee for employee in context.employees}
    absent_employee = employees_by_id.get(payload.employee_id)
    if absent_employee is None:
        return [("欠勤者のみ", {payload.employee_id})]
    lost_shifts = _absence_cover_items(context, payload, range_dates, original_assignments)

    def covers_any(employee, *, phase: int) -> bool:
        return any(
            _candidate_can_cover(context, employee, target_date, shift, phase)
            for target_date, shift in lost_shifts
        )

    def has_direct_cover_slot(employee_id: str) -> bool:
        for target_date, lost_shift in lost_shifts:
            assignment = original_assignments.get((employee_id, target_date))
            if not assignment:
                continue
            assigned_shift = context.shifts_by_id.get(assignment.shift_type_id)
            if not assigned_shift:
                continue
            related_floor = (
                assigned_shift.floor == lost_shift.floor
                or assigned_shift.floor == Floor.COMMON
            )
            if related_floor and _candidate_can_cover(
                context,
                employees_by_id[employee_id],
                target_date,
                lost_shift,
                phase=1,
            ):
                return True
        return False

    direct = {payload.employee_id}
    direct.update(
        employee.id
        for employee in context.employees
        if employee.id != payload.employee_id
        and has_direct_cover_slot(employee.id)
    )

    def same_floor_or_common(employee) -> bool:
        if absent_employee.primary_floor == Floor.COMMON:
            return True
        return employee.primary_floor in {absent_employee.primary_floor, Floor.COMMON}

    same_floor = {payload.employee_id}
    same_floor.update(
        employee.id
        for employee in context.employees
        if employee.id != payload.employee_id
        and same_floor_or_common(employee)
        and covers_any(employee, phase=1)
    )

    all_candidates = {payload.employee_id}
    all_candidates.update(
        employee.id
        for employee in context.employees
        if employee.id != payload.employee_id and covers_any(employee, phase=5)
    )

    stages: list[tuple[str, set[str]]] = []
    seen: set[frozenset[str]] = set()
    for label, candidates in (
        ("直接候補", direct),
        ("同所属・共通候補", same_floor),
        ("全候補", all_candidates),
    ):
        key = frozenset(candidates)
        if key not in seen:
            stages.append((label, candidates))
            seen.add(key)
    return stages


def _absence_dependent_successor_dates(
    context,
    payload: AbsencePayload,
    range_dates: list[date],
    original_assignments: dict[tuple[str, date], Assignment],
) -> tuple[set[date], list[dict[str, str]], list[str]]:
    dependent_dates: set[date] = set()
    dependent_items: list[dict[str, str]] = []
    manual_conflicts: list[str] = []
    period_start = context.period.start_date
    period_end = context.period.end_date
    for target_date in range_dates:
        assignment = original_assignments.get((payload.employee_id, target_date))
        if not assignment:
            continue
        shift = context.shifts_by_id.get(assignment.shift_type_id)
        if not shift or shift.category != ShiftCategory.NIGHT:
            continue
        for offset, successor_id in (
            (1, shift.successor_day1_id),
            (2, shift.successor_day2_id),
        ):
            if not successor_id:
                continue
            successor_date = target_date + timedelta(days=offset)
            if successor_date < period_start or successor_date > period_end:
                continue
            successor_assignment = original_assignments.get(
                (payload.employee_id, successor_date)
            )
            if not successor_assignment or successor_assignment.shift_type_id != successor_id:
                continue
            successor_shift = context.shifts_by_id.get(successor_id)
            dependent_dates.add(successor_date)
            dependent_items.append(
                {
                    "night_date": target_date.isoformat(),
                    "target_date": successor_date.isoformat(),
                    "shift_type_id": successor_id,
                    "symbol": successor_shift.symbol if successor_shift else successor_id,
                }
            )
            if successor_assignment.is_manual_fixed:
                symbol = successor_shift.symbol if successor_shift else successor_id
                manual_conflicts.append(
                    f"{successor_date.isoformat()}の{symbol}は、欠勤化する夜勤から派生した勤務ですが手動固定されています。"
                )
    return dependent_dates, dependent_items, manual_conflicts


def _absence_fixed_assignments_for_candidates(
    source: ScheduleVersion,
    payload: AbsencePayload,
    absence_shift: ShiftType,
    absence_dates: set[date],
    recalculation_dates: set[date],
    candidate_employee_ids: set[str],
) -> dict[tuple[str, date], str]:
    fixed: dict[tuple[str, date], str] = {}
    for assignment in source.assignments:
        key = (assignment.employee_id, assignment.target_date)
        in_absence_range = assignment.target_date in absence_dates
        in_recalculation_range = assignment.target_date in recalculation_dates
        if assignment.employee_id == payload.employee_id and in_absence_range:
            fixed[key] = absence_shift.id
        elif (
            not in_recalculation_range
            or assignment.is_manual_fixed
            or assignment.employee_id not in candidate_employee_ids
        ):
            fixed[key] = assignment.shift_type_id
    return fixed


def _preferred_assignments_for_candidates(
    source: ScheduleVersion,
    fixed_assignments: dict[tuple[str, date], str],
    recalculation_dates: set[date],
    candidate_employee_ids: set[str],
) -> dict[tuple[str, date], str]:
    return {
        (assignment.employee_id, assignment.target_date): assignment.shift_type_id
        for assignment in source.assignments
        if assignment.target_date in recalculation_dates
        and assignment.employee_id in candidate_employee_ids
        and (assignment.employee_id, assignment.target_date) not in fixed_assignments
    }


def _absence_request_overrides(
    payload: AbsencePayload,
    absence_shift: ShiftType,
    range_dates: set[date],
) -> dict[tuple[str, date], str | None]:
    return {
        (payload.employee_id, target_date): absence_shift.id
        for target_date in range_dates
    }


def _absence_ui_rest_request_blockers(
    context,
    payload: AbsencePayload,
    recalculation_dates: set[date],
    relaxed_request_keys: set[tuple[str, date]] | None = None,
) -> list[dict[str, str]]:
    employees_by_id = {employee.id: employee for employee in context.employees}
    relaxed_request_keys = relaxed_request_keys or set()
    blockers: list[dict[str, str]] = []
    for (employee_id, target_date), request in sorted(
        context.requests.items(),
        key=lambda item: (item[0][1], item[0][0]),
    ):
        if employee_id == payload.employee_id:
            continue
        if target_date not in recalculation_dates:
            continue
        if (employee_id, target_date) in relaxed_request_keys:
            continue
        if request.source != "UI":
            continue
        if request.request_type not in {RequestType.OFF, RequestType.PAID_LEAVE}:
            continue
        employee = employees_by_id.get(employee_id)
        blockers.append(
            {
                "employee_id": employee_id,
                "employee_name": employee.name if employee else employee_id,
                "target_date": target_date.isoformat(),
                "request_type": request.request_type.value,
                "label": (
                    "\u6709\u4f11\u5e0c\u671b"
                    if request.request_type == RequestType.PAID_LEAVE
                    else "\u5e0c\u671b\u4f11"
                ),
            }
        )
    return blockers


def _absence_request_blocker_message(blockers: list[dict[str, str]]) -> str:
    if not blockers:
        return ""
    return ABSENCE_FAILURE_MESSAGE


def _absence_attempt_holiday_issues(
    attempts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for attempt in attempts:
        for issue in attempt.get("holiday_issues", []):
            if not isinstance(issue, dict):
                continue
            if issue.get("employment_type") == EmploymentType.PART_TIME.value:
                continue
            key = (
                str(issue.get("employee_id", "")),
                str(issue.get("kind", "")),
                str(issue.get("message", "")),
            )
            if key in seen:
                continue
            seen.add(key)
            issues.append(issue)
    return [issue for issue in issues if isinstance(issue, dict)]


def _absence_change_stats(
    source: ScheduleVersion,
    target: ScheduleVersion,
) -> tuple[int, int]:
    source_assignments = {
        (assignment.employee_id, assignment.target_date): assignment.shift_type_id
        for assignment in source.assignments
    }
    changed_employees: set[str] = set()
    changed_cells = 0
    for assignment in target.assignments:
        key = (assignment.employee_id, assignment.target_date)
        if source_assignments.get(key) != assignment.shift_type_id:
            changed_cells += 1
            changed_employees.add(assignment.employee_id)
    return len(changed_employees), changed_cells


def _staffing_group_relaxation_index(context) -> dict[tuple[str, date], Any]:
    return {(group.rule_id, group.target_date): group for group in context.staffing_groups}


def _validate_absence_staffing_group_relaxations(
    context,
    payload: AbsencePayload,
    allowed_dates: set[date],
) -> tuple[dict[tuple[str, date], int], list[dict[str, Any]], str | None]:
    if not payload.staffing_group_relaxations:
        return {}, [], None
    groups = _staffing_group_relaxation_index(context)
    seen: set[tuple[str, date]] = set()
    relaxation_map: dict[tuple[str, date], int] = {}
    relaxation_items: list[dict[str, Any]] = []
    for item in payload.staffing_group_relaxations:
        key = (item.rule_id, item.target_date)
        if key in seen:
            return {}, [], "同じ勤務グループ緩和が重複しています。"
        seen.add(key)
        if item.target_date not in allowed_dates:
            return {}, [], "勤務グループ緩和の日付が欠勤補充の再調整範囲外です。"
        group = groups.get(key)
        if not group:
            return {}, [], "勤務グループ緩和の対象ルールが見つかりません。"
        if item.min_count >= group.min_count:
            return {}, [], "勤務グループ緩和は現在の下限人数より小さい値にしてください。"
        relaxation_map[key] = item.min_count
        relaxation_items.append(
            {
                "type": "absence_staffing_group_relaxation",
                "rule_id": item.rule_id,
                "group_name": group.name,
                "target_date": item.target_date.isoformat(),
                "original_min_count": group.min_count,
                "min_count": item.min_count,
            }
        )
    return relaxation_map, relaxation_items, None


def _absence_staffing_group_relaxation_candidates(
    *,
    source: ScheduleVersion,
    payload: AbsencePayload,
    base_context,
    absence_shift: ShiftType,
    range_date_set: set[date],
    diagnostic_recalculation_dates: set[date],
    request_overrides: dict[tuple[str, date], str | None],
    holiday_target_overrides: dict[str, int],
    relaxation_items: list[dict[str, Any]],
    limit_seconds: int,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    candidate_groups = [
        group
        for group in base_context.staffing_groups
        if group.target_date in diagnostic_recalculation_dates and group.min_count > 0
    ]
    candidate_groups.sort(key=lambda group: (group.target_date, group.name, group.rule_id))
    if not candidate_groups:
        return candidates

    diagnostic_fixed = _absence_fixed_assignments_for_candidates(
        source,
        payload,
        absence_shift,
        range_date_set,
        diagnostic_recalculation_dates,
        {employee.id for employee in base_context.employees},
    )
    started = time.monotonic()
    max_total_seconds = min(20, max(1, limit_seconds))
    for group in candidate_groups:
        if len(candidates) >= 8 or time.monotonic() - started >= max_total_seconds:
            break
        proposed_min = max(0, group.min_count - 1)
        result = generate_schedule(
            source.period_id,
            time_limit_seconds=3,
            request_overrides=request_overrides,
            fixed_assignments=diagnostic_fixed,
            preferred_assignments={},
            change_penalty_weight=500,
            holiday_target_overrides=holiday_target_overrides,
            staffing_group_relaxations={(group.rule_id, group.target_date): proposed_min},
            relaxations=relaxation_items,
            save=False,
            reason="欠勤補充勤務グループ緩和診断",
        )
        if "assignments" not in result:
            continue
        member_symbols = [
            base_context.shifts_by_id[shift_id].symbol
            for shift_id in group.member_shift_type_ids
            if shift_id in base_context.shifts_by_id
        ]
        candidates.append(
            {
                "rule_id": group.rule_id,
                "group_name": group.name,
                "target_date": group.target_date.isoformat(),
                "current_min_count": group.min_count,
                "min_count": proposed_min,
                "member_shifts": member_symbols,
                "message": (
                    f"{group.target_date.isoformat()}の勤務グループ「{group.name}」は"
                    f"{group.min_count}→{proposed_min}に下げると解ける可能性があります。"
                ),
            }
        )
    return candidates


def _run_absence_recalculation_windows(
    *,
    session,
    source: ScheduleVersion,
    payload: AbsencePayload,
    start_date: date,
    end_date: date,
    range_dates: list[date],
    range_date_set: set[date],
    original_assignments: dict[tuple[str, date], Assignment],
    base_context,
    absence_shift: ShiftType,
    request_overrides: dict[tuple[str, date], str | None],
    holiday_target_overrides: dict[str, int],
    relaxation_items: list[dict[str, Any]],
    holiday_adjustment: dict[str, Any],
    dependent_items: list[dict[str, str]],
    recalculation_windows: list[dict[str, Any]],
    stages: list[tuple[str, set[str]]],
    staffing_group_relaxations: dict[tuple[str, date], int],
    selected_staffing_group_relaxations: list[dict[str, Any]],
    time_limit_seconds: int,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    last_result: dict[str, Any] | None = None
    started_at = time.monotonic()
    diagnostic_recalculation_dates = recalculation_windows[-1]["dates"]
    time_limit_exhausted = False

    for window in recalculation_windows:
        recalculation_dates = window["dates"]
        recalculation_start_date = window["start_date"]
        recalculation_end_date = window["end_date"]
        window_label = window["label"]
        for stage_label, candidate_employee_ids in stages:
            attempt_label = f"{window_label} / {stage_label}"
            remaining_seconds = time_limit_seconds - (time.monotonic() - started_at)
            if remaining_seconds < 1:
                attempt = _absence_attempt(
                    attempt_label,
                    recalculation_start_date,
                    recalculation_end_date,
                    {
                        "status": "TIME_LIMIT",
                        "message": "欠勤補充の最大実行時間に達しました。",
                    },
                )
                attempt["recalculation_start_date"] = recalculation_start_date.isoformat()
                attempt["recalculation_end_date"] = recalculation_end_date.isoformat()
                attempts.append(attempt)
                time_limit_exhausted = True
                break

            fixed = _absence_fixed_assignments_for_candidates(
                source,
                payload,
                absence_shift,
                range_date_set,
                recalculation_dates,
                candidate_employee_ids,
            )
            holiday_issues = _holiday_feasibility_issues(
                base_context,
                fixed,
                holiday_target_overrides,
            )
            if holiday_issues:
                result = {
                    "status": SolverStatus.INFEASIBLE.value,
                    "message": "公休目標を満たせません。",
                    "holiday_issues": holiday_issues,
                }
                last_result = result
                attempt = _absence_attempt(
                    attempt_label,
                    recalculation_start_date,
                    recalculation_end_date,
                    result,
                )
                attempt["candidate_employee_count"] = len(candidate_employee_ids)
                attempt["recalculation_start_date"] = recalculation_start_date.isoformat()
                attempt["recalculation_end_date"] = recalculation_end_date.isoformat()
                attempt["dependent_successor_dates"] = dependent_items
                attempt["holiday_issues"] = holiday_issues
                attempts.append(attempt)
                continue

            preferred = _preferred_assignments_for_candidates(
                source,
                fixed,
                recalculation_dates,
                candidate_employee_ids,
            )
            manual_fixed = _manual_fixed_assignment_keys(
                source,
                fixed,
                exclude={(payload.employee_id, target_date) for target_date in range_date_set},
            )
            result = generate_schedule(
                source.period_id,
                time_limit_seconds=max(1, int(remaining_seconds)),
                request_overrides=request_overrides,
                fixed_assignments=fixed,
                manual_fixed_assignments=manual_fixed,
                preferred_assignments=preferred,
                change_penalty_weight=20_000,
                holiday_target_overrides=holiday_target_overrides,
                staffing_group_relaxations=staffing_group_relaxations,
                soft_staffing_groups=True,
                staffing_group_shortfall_weight=50,
                relaxations=relaxation_items,
                reason=(
                    f"欠勤補充: {start_date.isoformat()}～{end_date.isoformat()} "
                    f"({attempt_label})"
                ),
            )
            last_result = result
            attempt = _absence_attempt(
                attempt_label,
                recalculation_start_date,
                recalculation_end_date,
                result,
            )
            attempt["candidate_employee_count"] = len(candidate_employee_ids)
            attempt["recalculation_start_date"] = recalculation_start_date.isoformat()
            attempt["recalculation_end_date"] = recalculation_end_date.isoformat()
            attempt["dependent_successor_dates"] = dependent_items
            attempts.append(attempt)
            if "version" not in result:
                continue

            new_version = session.get(ScheduleVersion, result["version"]["id"])
            staffing_group_shortfalls = result.get("staffing_group_shortfalls", [])
            if new_version:
                new_version.parent_version_id = source.id
                for target_date in range_dates:
                    original = original_assignments[(payload.employee_id, target_date)]
                    absence_row = session.scalar(
                        select(Assignment).where(
                            Assignment.version_id == new_version.id,
                            Assignment.employee_id == payload.employee_id,
                            Assignment.target_date == target_date,
                        )
                    )
                    if absence_row:
                        absence_row.source = AssignmentSource.ABSENCE
                        absence_row.original_shift_type_id = original.shift_type_id
                        absence_row.metadata_json = {
                            "absence_range": {
                                "start_date": start_date.isoformat(),
                                "end_date": end_date.isoformat(),
                            },
                            "absence_window": {
                                "label": attempt_label,
                                "start_date": start_date.isoformat(),
                                "end_date": end_date.isoformat(),
                            },
                            "candidate_stage": attempt_label,
                            "recalculation_window": {
                                "start_date": recalculation_start_date.isoformat(),
                                "end_date": recalculation_end_date.isoformat(),
                            },
                            "dependent_successor_dates": dependent_items,
                            "holiday_target_adjustment": holiday_adjustment,
                            "staffing_group_relaxations": selected_staffing_group_relaxations,
                            "staffing_group_shortfalls": staffing_group_shortfalls,
                        }
                changed_employee_count, changed_cell_count = _absence_change_stats(
                    source,
                    new_version,
                )
                session.commit()
                result["version"] = new_version.to_dict()
            else:
                changed_employee_count = 0
                changed_cell_count = 0

            result["absence_range"] = {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            }
            result["absence_window"] = {
                "label": attempt_label,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            }
            result["recalculation_window"] = {
                "start_date": recalculation_start_date.isoformat(),
                "end_date": recalculation_end_date.isoformat(),
            }
            result["dependent_successor_dates"] = dependent_items
            result["absence_candidate_stage"] = attempt_label
            result["candidate_employee_count"] = len(candidate_employee_ids)
            result["changed_employee_count"] = changed_employee_count
            result["changed_cell_count"] = changed_cell_count
            result["absence_holiday_target_adjustment"] = holiday_adjustment
            result["staffing_group_relaxations"] = selected_staffing_group_relaxations
            result["staffing_group_shortfalls"] = staffing_group_shortfalls
            result["absence_attempts"] = attempts
            return result
        if time_limit_exhausted:
            break

    relaxation_candidates = (
        []
        if selected_staffing_group_relaxations
        else _absence_staffing_group_relaxation_candidates(
            source=source,
            payload=payload,
            base_context=base_context,
            absence_shift=absence_shift,
            range_date_set=range_date_set,
            diagnostic_recalculation_dates=diagnostic_recalculation_dates,
            request_overrides=request_overrides,
            holiday_target_overrides=holiday_target_overrides,
            relaxation_items=relaxation_items,
            limit_seconds=time_limit_seconds,
        )
    )
    blocking_requests = _absence_ui_rest_request_blockers(
        base_context,
        payload,
        diagnostic_recalculation_dates,
        {key for key, value in request_overrides.items() if value is None},
    )
    blocker_message = ""
    if False and blocking_requests:
        relaxed_request_overrides: dict[tuple[str, date], str | None] = dict(request_overrides)
        for item in blocking_requests:
            relaxed_request_overrides[
                (item["employee_id"], date.fromisoformat(item["target_date"]))
            ] = None
        diagnostic_fixed = _absence_fixed_assignments_for_candidates(
            source,
            payload,
            absence_shift,
            range_date_set,
            diagnostic_recalculation_dates,
            {employee.id for employee in base_context.employees},
        )
        diagnostic_result = generate_schedule(
            source.period_id,
            time_limit_seconds=max(1, min(20, time_limit_seconds)),
            request_overrides=relaxed_request_overrides,
            fixed_assignments=diagnostic_fixed,
            preferred_assignments={},
            change_penalty_weight=500,
            holiday_target_overrides=holiday_target_overrides,
            staffing_group_relaxations=staffing_group_relaxations,
            relaxations=relaxation_items,
            save=False,
            reason="欠勤補充診断",
        )
        if "assignments" in diagnostic_result:
            blocker_message = _absence_request_blocker_message(blocking_requests)
    error_message = (
        blocker_message
        or "\u6b20\u52e4\u88dc\u5145\u3092\u5b9f\u884c\u3067\u304d\u307e\u305b\u3093\u3002\u8868\u793a\u3055\u308c\u305f\u8a66\u884c\u7d50\u679c\u3092\u78ba\u8a8d\u3057\u3066\u304f\u3060\u3055\u3044\u3002"
    )
    holiday_issues = _absence_attempt_holiday_issues(attempts)
    return {
        "error": ABSENCE_FAILURE_MESSAGE,
        "attempts": attempts,
        "blocking_requests": blocking_requests,
        "holiday_issues": holiday_issues,
        "relaxation_candidates": relaxation_candidates,
        "solver": last_result or {},
    }


def _absence_holiday_target_adjustment(
    context,
    payload: AbsencePayload,
    range_dates: list[date],
    original_assignments: dict[tuple[str, date], Assignment],
) -> dict[str, Any]:
    employee = next(
        item for item in context.employees if item.id == payload.employee_id
    )
    setting = context.settings[payload.employee_id]
    if employee.employment_type == EmploymentType.PART_TIME:
        return {
            "employee_id": payload.employee_id,
            "deducted_units": 0,
            "original_target_units": setting.holiday_target_units,
            "adjusted_target_units": setting.holiday_target_units,
        }
    deducted_units = sum(
        context.shifts_by_id[assignment.shift_type_id].holiday_units
        for target_date in range_dates
        if (assignment := original_assignments.get((payload.employee_id, target_date)))
        and assignment.shift_type_id in context.shifts_by_id
    )
    original_target_units = setting.holiday_target_units
    adjusted_target_units = max(0, original_target_units - deducted_units)
    return {
        "employee_id": payload.employee_id,
        "deducted_units": deducted_units,
        "original_target_units": original_target_units,
        "adjusted_target_units": adjusted_target_units,
    }


def _holiday_feasibility_issues(
    context,
    fixed_assignments: dict[tuple[str, date], str],
    holiday_target_overrides: dict[str, int],
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    shifts = context.shifts_by_id
    for employee in context.employees:
        if employee.employment_type == EmploymentType.PART_TIME:
            continue
        target_units = holiday_target_overrides.get(
            employee.id,
            context.settings[employee.id].holiday_target_units,
        )
        fixed_units = sum(
            shifts[shift_id].holiday_units
            for (employee_id, _target_date), shift_id in fixed_assignments.items()
            if employee_id == employee.id and shift_id in shifts
        )
        open_dates = [
            target_date
            for target_date in context.dates
            if employee.is_available(target_date)
            and (employee.id, target_date) not in fixed_assignments
        ]
        max_units = fixed_units + 2 * len(open_dates)
        if fixed_units > target_units:
            issues.append(
                {
                    "employee_id": employee.id,
                    "employee_name": employee.name,
                    "employment_type": employee.employment_type.value,
                    "kind": "FIXED_HOLIDAY_EXCEEDS_TARGET",
                    "fixed_units": fixed_units,
                    "target_units": target_units,
                    "max_units": max_units,
                    "message": (
                        f"{employee.name}の固定済み公休が目標を超えています "
                        f"({fixed_units / 2:g}日 > {target_units / 2:g}日)"
                    ),
                }
            )
            issues.append(
                f"{employee.name}の固定済み公休が目標を超えています "
                f"({fixed_units / 2:g}日 > {target_units / 2:g}日)"
            )
        elif max_units < target_units:
            issues.append(
                {
                    "employee_id": employee.id,
                    "employee_name": employee.name,
                    "employment_type": employee.employment_type.value,
                    "kind": "HOLIDAY_TARGET_UNREACHABLE",
                    "fixed_units": fixed_units,
                    "target_units": target_units,
                    "max_units": max_units,
                    "message": (
                        f"{employee.name}の公休目標を満たせません "
                        f"(最大{max_units / 2:g}日 < 目標{target_units / 2:g}日)"
                    ),
                }
            )
            issues.append(
                f"{employee.name}の公休目標を満たせません "
                f"(最大{max_units / 2:g}日 < 目標{target_units / 2:g}日)"
            )
    structured_issues = [issue for issue in issues if isinstance(issue, dict)]
    for issue in structured_issues:
        employee_name = str(issue["employee_name"])
        fixed_units = int(issue["fixed_units"])
        target_units = int(issue["target_units"])
        max_units = int(issue["max_units"])
        if issue["kind"] == "FIXED_HOLIDAY_EXCEEDS_TARGET":
            issue["message"] = (
                f"{employee_name}\u306e\u56fa\u5b9a\u6e08\u307f\u516c\u4f11\u304c"
                f"\u76ee\u6a19\u3092\u8d85\u3048\u3066\u3044\u307e\u3059 "
                f"({fixed_units / 2:g}\u65e5 > {target_units / 2:g}\u65e5)"
            )
        elif issue["kind"] == "HOLIDAY_TARGET_UNREACHABLE":
            issue["message"] = (
                f"{employee_name}\u306e\u516c\u4f11\u76ee\u6a19\u3092"
                f"\u6e80\u305f\u305b\u307e\u305b\u3093 "
                f"(\u6700\u5927{max_units / 2:g}\u65e5 < "
                f"\u76ee\u6a19{target_units / 2:g}\u65e5)"
            )
    return structured_issues


def _load_version(version_id: str) -> ScheduleVersion | None:
    return get_session().scalar(
        select(ScheduleVersion)
        .where(ScheduleVersion.id == version_id)
        .options(
            selectinload(ScheduleVersion.assignments),
            selectinload(ScheduleVersion.warnings),
        )
    )


def _next_version_number(period_id: str) -> int:
    session = get_session()
    return (
        session.scalar(
            select(func.max(ScheduleVersion.version_number)).where(
                ScheduleVersion.period_id == period_id
            )
        )
        or 0
    ) + 1


def _copy_assignment(
    source: Assignment,
    version_id: str,
    *,
    shift_type: ShiftType | None = None,
    assignment_source: AssignmentSource | None = None,
    fixed: bool | None = None,
    original_shift_type_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Assignment:
    selected_shift = shift_type or source.shift_type
    return Assignment(
        version_id=version_id,
        employee_id=source.employee_id,
        target_date=source.target_date,
        shift_type_id=selected_shift.id,
        symbol_snapshot=selected_shift.symbol,
        source=assignment_source or source.source,
        is_manual_fixed=source.is_manual_fixed if fixed is None else fixed,
        is_extra_early=source.is_extra_early if shift_type is None else False,
        is_cross_floor=source.is_cross_floor if shift_type is None else False,
        is_part_replacement=source.is_part_replacement if shift_type is None else False,
        is_after_night_work=source.is_after_night_work if shift_type is None else False,
        original_shift_type_id=original_shift_type_id,
        metadata_json=metadata or dict(source.metadata_json),
    )


def _manual_fixed_assignment_keys(
    source: ScheduleVersion,
    fixed_assignments: dict[tuple[str, date], str],
    *,
    exclude: set[tuple[str, date]] | None = None,
) -> set[tuple[str, date]]:
    excluded = exclude or set()
    return {
        (assignment.employee_id, assignment.target_date)
        for assignment in source.assignments
        if assignment.is_manual_fixed
        and (assignment.employee_id, assignment.target_date) in fixed_assignments
        and (assignment.employee_id, assignment.target_date) not in excluded
    }


def create_edited_version(version_id: str, payload: EditVersionPayload) -> dict[str, Any]:
    session = get_session()
    source_version = _load_version(version_id)
    if not source_version:
        return {"error": "シフト版が見つかりません"}
    edit_map = {(item.employee_id, item.target_date): item for item in payload.edits}
    shifts = {
        item.id: item
        for item in session.scalars(
            select(ShiftType).where(
                ShiftType.id.in_([item.shift_type_id for item in payload.edits])
            )
        ).all()
    }
    if len(shifts) != len({item.shift_type_id for item in payload.edits}):
        return {"error": "存在しない勤務区分が含まれています"}
    try:
        context = load_context(session, source_version.period_id)
    except SchedulingInputError as error:
        return {"error": "編集内容を検証できません", "details": error.messages}
    employees_by_id = {employee.id: employee for employee in context.employees}
    validation_errors: list[str] = []
    for edit in payload.edits:
        employee = employees_by_id.get(edit.employee_id)
        shift = context.shifts_by_id.get(edit.shift_type_id)
        if not employee or not shift:
            continue
        request_item = context.requests.get((edit.employee_id, edit.target_date))
        explicit_request = (
            request_item is not None
            and request_item.request_type == RequestType.SHIFT
            and request_item.shift_type_id == edit.shift_type_id
        )
        if (
            shift.request_only
            and not explicit_request
            and not is_full_time_request_day_allowed_by_default(context, employee, shift)
        ):
            validation_errors.append(
                f"{employee.name}の{edit.target_date.isoformat()}に希望時のみ勤務"
                f"{shift.symbol}を希望なしで保存できません"
            )
        if shift.part_time_only and employee.employment_type != EmploymentType.PART_TIME:
            validation_errors.append(
                f"{employee.name}の{edit.target_date.isoformat()}にパート限定勤務"
                f"{shift.symbol}を保存できません"
            )
        if not is_request_day_shift_allowed(employee, shift):
            validation_errors.append(
                f"{employee.name}の{edit.target_date.isoformat()}に正社員希望日勤"
                f"{shift.symbol}を保存できません"
            )
        if is_extra_early_shift(shift) and not employee.can_extra_early:
            validation_errors.append(
                f"{employee.name}の{edit.target_date.isoformat()}にバイト早出を保存できません"
            )
    if validation_errors:
        return {
            "error": "現在ルールに反する勤務があるため保存できません",
            "details": validation_errors,
            "validation_errors": validation_errors,
        }
    version = ScheduleVersion(
        period_id=source_version.period_id,
        version_number=_next_version_number(source_version.period_id),
        status=VersionStatus.DRAFT,
        parent_version_id=source_version.id,
        reason=payload.reason,
        solver_status=SolverStatus.SUCCESS_WITH_WARNINGS,
        solver_seconds=0,
        relaxations=[],
        input_fingerprint=source_version.input_fingerprint,
    )
    session.add(version)
    session.flush()
    for source in source_version.assignments:
        edit = edit_map.get((source.employee_id, source.target_date))
        if edit:
            session.add(
                _copy_assignment(
                    source,
                    version.id,
                    shift_type=shifts[edit.shift_type_id],
                    assignment_source=AssignmentSource.MANUAL,
                    fixed=edit.fixed,
                    original_shift_type_id=source.shift_type_id,
                    metadata={"edit_reason": payload.reason},
                )
            )
        else:
            session.add(_copy_assignment(source, version.id))
    session.commit()
    errors = validate_version(version.id)
    if errors:
        for message in errors:
            session.add(
                ScheduleWarning(
                    version_id=version.id,
                    code="DRAFT_VALIDATION_ERROR",
                    severity="ERROR",
                    message=message,
                )
            )
        session.commit()
    return {"version": version.to_dict(), "validation_errors": errors}


def _create_absence_version_legacy(
    version_id: str,
    payload: AbsencePayload,
    *,
    time_limit_seconds: int = 300,
) -> dict[str, Any]:
    session = get_session()
    source = _load_version(version_id)
    if not source:
        return {"error": "シフト版が見つかりません"}
    absent_assignment = next(
        (
            item
            for item in source.assignments
            if item.employee_id == payload.employee_id and item.target_date == payload.target_date
        ),
        None,
    )
    if not absent_assignment:
        return {"error": "欠勤対象セルが見つかりません"}
    absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
    if not absence_shift:
        absence_shift = session.scalar(
            select(ShiftType).where(ShiftType.category == ShiftCategory.ABSENCE)
        )
    if not absence_shift:
        absence_shift = ensure_system_shift_types(session)
    attempts: list[dict[str, Any]] = []
    last_result: dict[str, Any] | None = None
    started_at = time.monotonic()
    for label, start_date, end_date in _absence_windows(
        source,
        payload.target_date,
        is_night=absent_assignment.shift_type.category == ShiftCategory.NIGHT,
    ):
        remaining_seconds = time_limit_seconds - (time.monotonic() - started_at)
        if remaining_seconds < 1:
            attempts.append(
                _absence_attempt(
                    label,
                    start_date,
                    end_date,
                    {
                        "status": "TIME_LIMIT",
                        "message": "欠勤補充の最大実行時間に達しました。",
                    },
                )
            )
            break
        fixed = _absence_fixed_assignments(
            source,
            payload,
            absence_shift,
            start_date,
            end_date,
        )
        manual_fixed = _manual_fixed_assignment_keys(
            source,
            fixed,
            exclude={(payload.employee_id, payload.target_date)},
        )
        result = generate_schedule(
            source.period_id,
            time_limit_seconds=max(1, int(remaining_seconds)),
            fixed_assignments=fixed,
            manual_fixed_assignments=manual_fixed,
            reason=(
                f"欠勤補充: {payload.target_date.isoformat()} "
                f"({label} {start_date.isoformat()}〜{end_date.isoformat()})"
            ),
        )
        last_result = result
        attempts.append(_absence_attempt(label, start_date, end_date, result))
        if "version" not in result:
            continue
        new_version = session.get(ScheduleVersion, result["version"]["id"])
        if new_version:
            new_version.parent_version_id = source.id
            absence_row = session.scalar(
                select(Assignment).where(
                    Assignment.version_id == new_version.id,
                    Assignment.employee_id == payload.employee_id,
                    Assignment.target_date == payload.target_date,
                )
            )
            if absence_row:
                absence_row.source = AssignmentSource.ABSENCE
                absence_row.original_shift_type_id = absent_assignment.shift_type_id
                absence_row.metadata_json = {
                    "absence_window": {
                        "label": label,
                        "start_date": start_date.isoformat(),
                        "end_date": end_date.isoformat(),
                    },
                }
            session.commit()
            result["version"] = new_version.to_dict()
        result["absence_window"] = {
            "label": label,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        }
        result["absence_attempts"] = attempts
        return result
    return {
        "error": "欠勤補充を実行できません。試行した再調整範囲でも条件を満たせません。",
        "attempts": attempts,
        "solver": last_result or {},
    }


def create_absence_version(
    version_id: str,
    payload: AbsencePayload,
    *,
    time_limit_seconds: int = 300,
) -> dict[str, Any]:
    session = get_session()
    source = _load_version(version_id)
    if not source:
        return {"error": "シフト版が見つかりません"}

    try:
        start_date, end_date = _absence_range(payload)
    except ValueError as error:
        return {"error": str(error)}
    if start_date < source.period.start_date or end_date > source.period.end_date:
        return {"error": "欠勤期間は対象期間内で指定してください"}

    range_dates = _date_range(start_date, end_date)
    range_date_set = set(range_dates)
    original_assignments = {
        (assignment.employee_id, assignment.target_date): assignment
        for assignment in source.assignments
    }
    missing_dates = [
        target_date
        for target_date in range_dates
        if (payload.employee_id, target_date) not in original_assignments
    ]
    if missing_dates:
        return {
            "error": "欠勤対象セルが見つかりません",
            "missing_dates": [target_date.isoformat() for target_date in missing_dates],
        }

    try:
        base_context = load_context(session, source.period_id)
    except SchedulingInputError as error:
        return {"error": "欠勤補充条件を検証できません", "details": error.messages}
    holiday_adjustment = _absence_holiday_target_adjustment(
        base_context,
        payload,
        range_dates,
        original_assignments,
    )
    holiday_target_overrides = (
        {payload.employee_id: holiday_adjustment["adjusted_target_units"]}
        if holiday_adjustment["deducted_units"]
        else {}
    )
    relaxation_items = (
        [{"type": "absence_holiday_target_override", **holiday_adjustment}]
        if holiday_adjustment["deducted_units"]
        else []
    )
    dependent_dates, dependent_items, manual_conflicts = _absence_dependent_successor_dates(
        base_context,
        payload,
        range_dates,
        original_assignments,
    )
    if manual_conflicts:
        result = {
            "status": SolverStatus.INFEASIBLE.value,
            "message": " / ".join(manual_conflicts),
        }
        attempt = _absence_attempt("夜勤派生固定確認", start_date, end_date, result)
        attempt["dependent_successor_dates"] = dependent_items
        return {
            "error": "欠勤補充を実行できません。欠勤化する夜勤の派生勤務が手動固定されています。",
            "attempts": [attempt],
            "solver": result,
        }
    minimal_recalculation_dates = set(range_dates) | dependent_dates
    recalculation_windows = _absence_recalculation_windows(
        source.period.end_date,
        start_date,
        minimal_recalculation_dates,
    )
    allowed_recalculation_dates = set().union(
        *(window["dates"] for window in recalculation_windows)
    )
    (
        staffing_group_relaxations,
        selected_staffing_group_relaxations,
        relaxation_error,
    ) = _validate_absence_staffing_group_relaxations(
        base_context,
        payload,
        allowed_recalculation_dates,
    )
    if relaxation_error:
        return {"error": relaxation_error}

    absence_shift = _absence_shift(session)
    request_overrides = _absence_request_overrides(payload, absence_shift, range_date_set)
    relaxation_items = [*relaxation_items, *selected_staffing_group_relaxations]
    stages = _absence_candidate_stages(source, payload, range_dates, original_assignments)
    return _run_absence_recalculation_windows(
        session=session,
        source=source,
        payload=payload,
        start_date=start_date,
        end_date=end_date,
        range_dates=range_dates,
        range_date_set=range_date_set,
        original_assignments=original_assignments,
        base_context=base_context,
        absence_shift=absence_shift,
        request_overrides=request_overrides,
        holiday_target_overrides=holiday_target_overrides,
        relaxation_items=relaxation_items,
        holiday_adjustment=holiday_adjustment,
        dependent_items=dependent_items,
        recalculation_windows=recalculation_windows,
        stages=stages,
        staffing_group_relaxations=staffing_group_relaxations,
        selected_staffing_group_relaxations=selected_staffing_group_relaxations,
        time_limit_seconds=time_limit_seconds,
    )


def create_local_regeneration(
    version_id: str, payload: LocalRegeneratePayload
) -> dict[str, Any]:
    source = _load_version(version_id)
    if not source:
        return {"error": "シフト版が見つかりません"}
    selected_employees = set(payload.employee_ids)
    fixed_ids = set(payload.fixed_assignment_ids)
    fixed: dict[tuple[str, Any], str] = {}
    for assignment in source.assignments:
        in_date_range = payload.start_date <= assignment.target_date <= payload.end_date
        employee_selected = not selected_employees or assignment.employee_id in selected_employees
        if (
            not in_date_range
            or not employee_selected
            or assignment.id in fixed_ids
            or assignment.is_manual_fixed
        ):
            fixed[(assignment.employee_id, assignment.target_date)] = assignment.shift_type_id
    result = generate_schedule(
        source.period_id,
        fixed_assignments=fixed,
        manual_fixed_assignments=_manual_fixed_assignment_keys(source, fixed),
        reason=(
            f"局所再生成: {payload.start_date.isoformat()}～"
            f"{payload.end_date.isoformat()}"
        ),
    )
    if "version" in result:
        session = get_session()
        new_version = session.get(ScheduleVersion, result["version"]["id"])
        if new_version:
            new_version.parent_version_id = source.id
            session.commit()
            result["version"] = new_version.to_dict()
    return result
