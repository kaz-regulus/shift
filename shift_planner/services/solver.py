from __future__ import annotations

import os
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from ortools.sat.python import cp_model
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
from shift_planner.models import (
    Assignment,
    Employee,
    ScheduleVersion,
    ScheduleWarning,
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
from shift_planner.services.request_day_shifts import (
    is_full_time_request_day_allowed_by_default,
    is_weekday_default_shift_request,
)
from shift_planner.services.request_staffing import request_only_staffing_minimums
from shift_planner.services.restrictions import (
    requested_recovery_work,
    recovery_override_ids,
    SYSTEM_CATEGORIES,
    is_explicit_shift_request,
    is_shift_allowed,
    shift_matches_target,
    shift_restriction_reasons,
)
from shift_planner.services.scheduling_context import (
    SchedulingContext,
    SchedulingInputError,
    employee_can_cover_part_replacement,
    is_part_replacement_shift,
    load_context,
    part_replacement_additions,
    part_replacement_requirements,
    protected_non_work_shift_ids_by_date,
    start_post_night_requests,
)
from shift_planner.services.shift_helpers import is_extra_early_shift

REQUEST_ONLY_HALF_DAY_CODES = {
    "PAID_EARLY",
}


@dataclass(slots=True)
class SolveResult:
    status: SolverStatus
    assignments: dict[tuple[str, date], str] = field(default_factory=dict)
    extra_early: set[tuple[str, date]] = field(default_factory=set)
    staffing_group_shortfalls: list[dict[str, Any]] = field(default_factory=list)
    objective: float | None = None
    elapsed_seconds: float = 0
    model_build_seconds: float = 0
    solver_seconds: float = 0
    variable_count: int = 0
    worker_count: int = 1
    phase: int = 1
    message: str | None = None
    constraint_issues: list[dict[str, Any]] = field(default_factory=list)


ProgressCallback = Callable[[dict[str, Any]], None]


def _resolve_worker_count(configured_count: int | None) -> int:
    if configured_count and configured_count > 0:
        return configured_count
    cpu_count = os.cpu_count() or 2
    return max(1, min(cpu_count - 1, 8))


def _performance_payload(
    result: SolveResult,
    *,
    save_validate_seconds: float = 0,
) -> dict[str, Any]:
    return {
        "model_build_seconds": round(result.model_build_seconds, 3),
        "solver_seconds": round(result.solver_seconds, 3),
        "save_validate_seconds": round(save_validate_seconds, 3),
        "variable_count": result.variable_count,
        "worker_count": result.worker_count,
        "phase": result.phase,
    }


def _unavailable_shift_issue(
    context: SchedulingContext,
    employee: Employee,
    target_date: date,
    shift: ShiftType,
    *,
    code: str,
    phase: int,
    explicit_request: bool = False,
) -> dict[str, Any]:
    reasons = shift_restriction_reasons(
        context,
        employee,
        target_date,
        shift,
        phase=phase,
        request_mode=True,
        ignore_employee_bans=explicit_request,
        ignore_floor_restriction=explicit_request,
    )
    reason_messages = [item.reason for item in reasons]
    suggestions = [item.suggestion for item in reasons]
    restriction_type = reasons[0].restriction_type if reasons else "固定条件"
    request = context.requests.get((employee.id, target_date))
    weekday_default_request = is_weekday_default_shift_request(request, shift.id)
    if (
        shift.request_only
        and not explicit_request
        and not weekday_default_request
        and not is_full_time_request_day_allowed_by_default(context, employee, shift)
    ):
        source_label = "曜日既定" if request and request.source == "PART_DEFAULT" else "固定条件"
        reason_messages.append(
            f"{source_label}で指定されていますが、この勤務は「希望時のみ生成」が有効です"
        )
        suggestions.append(
            "曜日既定として使う場合は勤務区分の「希望のみ」を無にするか、勤務希望表で明示入力してください。"
        )
        if not reasons:
            restriction_type = "希望時のみ生成"
    reason = "、".join(reason_messages) or "他の固定条件と競合しています"
    suggestion = " ".join(dict.fromkeys(suggestions))
    return {
        "code": code,
        "severity": "ERROR",
        "employee_id": employee.id,
        "employee_name": employee.name,
        "target_date": target_date.isoformat(),
        "shift_type_id": shift.id,
        "shift_symbol": shift.symbol,
        "restriction_type": restriction_type,
        "reason": reason,
        "message": (
            f"{employee.name} {target_date.isoformat()} {shift.symbol}: "
            f"{reason}。配置できません。"
        ),
        "suggestion": suggestion or "勤務希望、固定勤務、禁止設定を確認してください。",
    }


def _issue_result(
    issue: dict[str, Any],
    *,
    phase: int,
    started: float,
) -> SolveResult:
    return SolveResult(
        status=SolverStatus.INFEASIBLE,
        message=str(issue["message"]),
        constraint_issues=[issue],
        phase=phase,
        elapsed_seconds=time.monotonic() - started,
    )


def _no_assignable_shift_issue(
    context: SchedulingContext,
    employee: Employee,
    target_date: date,
    *,
    phase: int,
) -> dict[str, Any]:
    request = context.requests.get((employee.id, target_date))
    restriction_types: list[str] = []
    for shift in context.shifts:
        explicit_request = is_explicit_shift_request(request, shift.id)
        for reason in shift_restriction_reasons(
            context,
            employee,
            target_date,
            shift,
            phase=phase,
            request_mode=explicit_request,
            ignore_employee_bans=explicit_request,
            ignore_floor_restriction=explicit_request,
        ):
            if reason.restriction_type not in restriction_types:
                restriction_types.append(reason.restriction_type)
    reason_text = "、".join(restriction_types[:5]) or "固定条件"
    return {
        "code": "NO_ASSIGNABLE_SHIFT",
        "severity": "ERROR",
        "employee_id": employee.id,
        "employee_name": employee.name,
        "target_date": target_date.isoformat(),
        "shift_type_id": None,
        "shift_symbol": None,
        "restriction_type": "配置候補",
        "reason": f"配置可能な勤務がありません（主な制約: {reason_text}）",
        "message": (
            f"{employee.name} {target_date.isoformat()}: 配置可能な勤務がありません。"
            f"主な制約は{reason_text}です。"
        ),
        "suggestion": "勤務希望、勤務種既定、所属、権限、禁止設定を確認してください。",
    }


def _inactive_shift_issue(
    employee: Employee,
    target_date: date,
    shift_id: str,
    *,
    code: str,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": "ERROR",
        "employee_id": employee.id,
        "employee_name": employee.name,
        "target_date": target_date.isoformat(),
        "shift_type_id": shift_id,
        "shift_symbol": shift_id,
        "restriction_type": "勤務区分の使用状態",
        "reason": "勤務区分が使用停止または存在しません",
        "message": (
            f"{employee.name} {target_date.isoformat()} {shift_id}: "
            "勤務区分が使用停止または存在しないため配置できません。"
        ),
        "suggestion": "勤務区分の使用状態と固定勤務を確認してください。",
    }


def _latest_assignment_hints(
    period_id: str,
) -> dict[tuple[str, date], str]:
    session = get_session()
    version = session.scalar(
        select(ScheduleVersion)
        .where(
            ScheduleVersion.period_id == period_id,
            ScheduleVersion.status != VersionStatus.ARCHIVED,
        )
        .options(selectinload(ScheduleVersion.assignments))
        .order_by(ScheduleVersion.version_number.desc())
        .limit(1)
    )
    if not version:
        return {}
    return {
        (assignment.employee_id, assignment.target_date): assignment.shift_type_id
        for assignment in version.assignments
    }


def _eligible_shift(
    context: SchedulingContext,
    employee: Employee,
    target_date: date,
    shift: ShiftType,
    phase: int,
    request_overrides: dict[tuple[str, date], str | None],
) -> bool:
    def has_explicit_shift_request() -> bool:
        request = context.requests.get((employee.id, target_date))
        return is_explicit_shift_request(request, shift.id)

    def has_part_weekly_default_shift() -> bool:
        request = context.requests.get((employee.id, target_date))
        if is_weekday_default_shift_request(request, shift.id):
            return True
        if (employee.id, target_date) in context.part_default_suppressions:
            return False
        pattern = context.part_patterns.get((employee.id, target_date.weekday()))
        return pattern is not None and pattern.shift_type_id == shift.id

    key = employee.id, target_date
    if shift.is_night_leader and target_date in context.external_leaders:
        return False
    fixed_shift_id = context.fixed_assignments.get(key)
    if context.staffing_exceptions.get((target_date, shift.credited_shift_id() or shift.id), 1) is None:
        request = context.requests.get(key)
        manual = key in context.manual_fixed_assignments and fixed_shift_id == shift.id
        requested = request and request.request_type == RequestType.SHIFT and request.shift_type_id == shift.id
        default = not request and employee.employment_type == EmploymentType.PART_TIME and has_part_weekly_default_shift()
        if not (manual or requested or default):
            return False
    if fixed_shift_id == shift.id:
        if shift.category == ShiftCategory.ABSENCE:
            return True
        if (
            shift.request_only
            and not has_explicit_shift_request()
            and not has_part_weekly_default_shift()
            and not is_full_time_request_day_allowed_by_default(context, employee, shift)
        ):
            return False
        return is_shift_allowed(
            context,
            employee,
            target_date,
            shift,
            phase=phase,
            request_mode=True,
            ignore_employee_bans=has_explicit_shift_request(),
            ignore_floor_restriction=has_explicit_shift_request(),
        )
    override_key = (employee.id, target_date)
    if override_key in request_overrides and request_overrides[override_key] == shift.id:
        return is_shift_allowed(
            context, employee, target_date, shift, phase=phase, request_mode=True
        )
    if has_explicit_shift_request():
        return is_shift_allowed(
            context,
            employee,
            target_date,
            shift,
            phase=phase,
            request_mode=True,
            ignore_employee_bans=True,
            ignore_floor_restriction=True,
        )
    if has_part_weekly_default_shift():
        return is_shift_allowed(
            context, employee, target_date, shift, phase=phase, request_mode=True
        )
    if shift.category in SYSTEM_CATEGORIES:
        return is_shift_allowed(context, employee, target_date, shift, phase=phase)
    if shift.request_only and not is_full_time_request_day_allowed_by_default(
        context, employee, shift
    ):
        return False
    if shift.code in AUTO_HALF_HOLIDAY_CODES:
        if (
            can_auto_half_holiday(context, employee)
            and shift.holiday_units == 1
            and shift.paid_leave_units == 0
            and (employee.id, target_date) not in context.requests
            and (employee.id, target_date) not in context.fixed_assignments
        ):
            return is_shift_allowed(context, employee, target_date, shift, phase=phase)
        return False
    if shift.code in REQUEST_ONLY_HALF_DAY_CODES:
        return False
    if is_extra_early_shift(shift):
        request_item = context.requests.get((employee.id, target_date))
        if request_item and request_item.request_type in {
            RequestType.OFF,
            RequestType.PAID_LEAVE,
        }:
            return False
        return phase >= 5 and is_shift_allowed(
            context,
            employee,
            target_date,
            shift,
            phase=phase,
        )
    if shift.category == ShiftCategory.ABSENCE:
        return False
    return is_shift_allowed(context, employee, target_date, shift, phase=phase)


def _group_credited_shift_ids_by_date(context: SchedulingContext) -> dict[date, set[str]]:
    shifts_by_id = context.shifts_by_id
    credited_by_date: dict[date, set[str]] = defaultdict(set)
    for group in context.staffing_groups:
        for shift_id in group.member_shift_type_ids:
            credited_id = shifts_by_id[shift_id].credited_shift_id()
            if credited_id:
                credited_by_date[group.target_date].add(credited_id)
    return credited_by_date


def staffing_count_bounds(
    context: SchedulingContext,
    replacement_additions: dict[tuple[date, str], int] | None = None,
    *,
    include_fixed: bool = True,
) -> dict[tuple[date, str], tuple[int, bool]]:
    """Return each credited shift's minimum and whether its count is exact."""
    from shift_planner.services.staffing_overrides import fixed_staffing

    fixed = fixed_staffing(context) if include_fixed else {}
    if replacement_additions is None:
        replacement_additions = part_replacement_additions(context)
    minimums = request_only_staffing_minimums(context)
    credited_ids = {
        credited for shift in context.shifts
        if (credited := shift.credited_shift_id()) is not None
    }
    flexible_ids = {
        credited for shift in context.shifts
        if shift.allow_without_staffing_rule
        and (credited := shift.credited_shift_id()) is not None
    }
    group_ids = _group_credited_shift_ids_by_date(context)
    bounds = {}
    for day in context.dates:
        for credited_id in sorted(credited_ids):
            key = (day, credited_id)
            exact = key in context.staffing or not (
                credited_id in flexible_ids or credited_id in group_ids.get(day, set())
            )
            required = context.staffing.get(key, 0) if exact else 0
            if key in context.staffing_exceptions:
                required = context.staffing_exceptions[key] or 0
                exact = True
            else:
                required += replacement_additions.get(key, 0)
                if key not in context.staffing:
                    required = max(required, minimums.get(key, 0))
            if exact:
                required = max(required, len(fixed.get(key, {})))
            bounds[key] = (required, exact)
    return bounds


def night_recovery_shift_ids(
    context: SchedulingContext, employee: Employee, recovery_date: date, phase: int,
    *, include_requests: bool = True,
) -> set[str]:
    """Share the night -> post-night -> rest/paid/allowed-work alternatives."""
    codes = context.shifts_by_code
    result = {
        shift.id for shift in (
            codes.get("REST") or codes.get("SHIFT_REST"),
            codes.get("PAID") or codes.get("SHIFT_PAID_LEAVE"),
        ) if shift is not None
    }
    request = context.requests.get((employee.id, recovery_date))
    if employee.can_after_night_work and request and request.shift_type_id:
        shift = context.shifts_by_id.get(request.shift_type_id)
        if shift and shift.category in {ShiftCategory.EARLY, ShiftCategory.DAY, ShiftCategory.LATE}:
            result.add(shift.id)
    elif employee.can_after_night_work and phase >= 4:
        result.update(shift.id for shift in context.shifts if shift.category == ShiftCategory.EARLY)
    if include_requests:
        result.update(recovery_override_ids(context, employee.id, recovery_date))
    return result


def _staffing_group_shortfalls(
    context: SchedulingContext,
    assignments: dict[tuple[str, date], str],
) -> list[dict[str, Any]]:
    shortfalls: list[dict[str, Any]] = []
    employees_by_id = {employee.id: employee for employee in context.employees}
    for group in context.staffing_groups:
        actual = sum(
            target_date == group.target_date and shift_id in group.member_shift_type_ids
            for (employee_id, target_date), shift_id in assignments.items()
            if employee_id in employees_by_id
            and not employees_by_id[employee_id].excluded_from_staffing_count
        )
        if actual >= group.min_count:
            continue
        shortfalls.append(
            {
                "rule_id": group.rule_id,
                "group_name": group.name,
                "target_date": group.target_date.isoformat(),
                "required_count": group.min_count,
                "actual_count": actual,
                "shortage_count": group.min_count - actual,
                "member_shifts": [
                    context.shifts_by_id[shift_id].symbol
                    for shift_id in group.member_shift_type_ids
                    if shift_id in context.shifts_by_id
                ],
            }
        )
    return shortfalls


def _fixed_paid_leave_units_for_employee(
    context: SchedulingContext,
    employee_id: str,
) -> int:
    total = 0
    for (request_employee_id, _), item in context.requests.items():
        if request_employee_id != employee_id:
            continue
        if item.request_type == RequestType.PAID_LEAVE:
            shift = context.shifts_by_id.get(item.shift_type_id or "")
            total += shift.paid_leave_units if shift and shift.paid_leave_units else 2
        elif item.request_type == RequestType.SHIFT and item.shift_type_id:
            total += context.shifts_by_id[item.shift_type_id].paid_leave_units
    return total


def _ordinary_day_check(context: SchedulingContext):
    """日付固有の配置条件がない在籍日だけ、職員別の候補を再利用できる。"""
    disabled = {day for (day, _), count in context.staffing_exceptions.items() if count is None}
    disabled.update(day for day, _ in context.group_floors)
    weekday_sensitive = {row[0] for row in context.weekday_bans | context.weekday_category_bans}

    def ordinary(employee_id: str, day: date) -> bool:
        key = employee_id, day
        return (
            day not in disabled and day not in context.external_leaders
            and employee_id not in weekday_sensitive and key not in context.requests
            and key not in context.fixed_assignments
            and (employee_id, day.weekday()) not in context.part_patterns
            and key not in context.part_default_suppressions
        )

    return ordinary


def solve_context(
    context: SchedulingContext,
    *,
    phase: int,
    time_limit_seconds: float,
    request_overrides: dict[tuple[str, date], str | None] | None = None,
    preferred_assignments: dict[tuple[str, date], str] | None = None,
    change_penalty_weight: int = 500,
    holiday_target_overrides: dict[str, int] | None = None,
    soft_staffing_groups: bool = False,
    staffing_group_shortfall_weight: int = 50,
    optimize: bool = True,
    diagnostic_night_limits: dict[str, int] | None = None,
    solver_worker_count: int | None = None,
    solver_hints: dict[tuple[str, date], str] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> SolveResult:
    started = time.monotonic()
    from shift_planner.services.search_control import active_search
    control = active_search.get()
    if control:
        control.check()
    model = cp_model.CpModel()
    shifts_by_id = context.shifts_by_id
    shifts_by_code = context.shifts_by_code
    employees_by_id = {employee.id: employee for employee in context.employees}
    request_overrides = request_overrides or {}
    preferred_assignments = preferred_assignments or {}
    solver_hints = solver_hints or {}
    holiday_target_overrides = holiday_target_overrides or context.holiday_target_overrides
    variables: dict[tuple[str, date, str], cp_model.IntVar] = {}
    variables_by_date_shift: dict[tuple[date, str], list[cp_model.IntVar]] = defaultdict(list)
    variables_by_date_credited: dict[tuple[date, str], list[cp_model.IntVar]] = defaultdict(list)
    employee_variables_by_date_shift: dict[
        tuple[date, str], list[tuple[str, cp_model.IntVar]]
    ] = defaultdict(list)
    countable_variables_by_date_shift: dict[tuple[date, str], list[cp_model.IntVar]] = defaultdict(list)
    countable_variables_by_date_credited: dict[tuple[date, str], list[cp_model.IntVar]] = defaultdict(list)
    countable_employee_variables_by_date_shift: dict[
        tuple[date, str], list[tuple[str, cp_model.IntVar]]
    ] = defaultdict(list)
    employee_date_work_vars: dict[tuple[str, date], list[cp_model.IntVar]] = defaultdict(list)
    employee_date_non_work_vars: dict[tuple[str, date], list[cp_model.IntVar]] = defaultdict(list)
    employee_extra_early_vars: dict[str, list[cp_model.IntVar]] = defaultdict(list)
    employee_category_vars: dict[tuple[str, ShiftCategory], list[cp_model.IntVar]] = defaultdict(list)
    employee_holiday_terms: dict[str, list[cp_model.LinearExpr]] = defaultdict(list)
    employee_paid_terms: dict[str, list[cp_model.LinearExpr]] = defaultdict(list)
    employee_half_holiday_vars: dict[str, list[cp_model.IntVar]] = defaultdict(list)
    employee_auto_half_holiday_vars: dict[str, list[cp_model.IntVar]] = defaultdict(list)
    day_variables: dict[tuple[str, date], list[cp_model.IntVar]] = defaultdict(list)
    paid_shortfalls: list[cp_model.IntVar] = []
    night_excess: list[cp_model.IntVar] = []
    night_deviations: list[cp_model.IntVar] = []
    soft_penalties: list[cp_model.LinearExpr] = []
    relief_penalties: list[cp_model.LinearExpr] = []
    auto_half_holiday_penalties: list[cp_model.IntVar] = []
    staffing_group_shortfall_penalties: list[cp_model.IntVar] = []

    # Only plain days share eligibility. Keep the cache local to this model/phase.
    ordinary_day = _ordinary_day_check(context)
    for employee in context.employees:
        ordinary = None
        for target_date in context.dates:
            if not employee.is_available(target_date):
                continue
            key = employee.id, target_date
            reusable = key not in request_overrides and ordinary_day(employee.id, target_date)
            candidates = ordinary if reusable else None
            if candidates is None:
                candidates = [s for s in context.shifts if _eligible_shift(
                    context, employee, target_date, s, phase, request_overrides)]
                if reusable:
                    ordinary = candidates
            for shift in candidates:
                variable = model.new_bool_var(
                    f"x_{employee.code}_{target_date.isoformat()}_{shift.code}"
                )
                variables[(employee.id, target_date, shift.id)] = variable
                variables_by_date_shift[(target_date, shift.id)].append(variable)
                employee_variables_by_date_shift[(target_date, shift.id)].append(
                    (employee.id, variable)
                )
                credited_shift_id = shift.credited_shift_id()
                if credited_shift_id:
                    variables_by_date_credited[(target_date, credited_shift_id)].append(
                        variable
                    )
                if not employee.excluded_from_staffing_count:
                    countable_variables_by_date_shift[(target_date, shift.id)].append(
                        variable
                    )
                    countable_employee_variables_by_date_shift[
                        (target_date, shift.id)
                    ].append((employee.id, variable))
                    if credited_shift_id:
                        countable_variables_by_date_credited[
                            (target_date, credited_shift_id)
                        ].append(variable)
                employee_category_vars[(employee.id, shift.category)].append(variable)
                if shift.counts_as_work_day:
                    employee_date_work_vars[(employee.id, target_date)].append(variable)
                elif shift.category != ShiftCategory.ABSENCE:
                    employee_date_non_work_vars[(employee.id, target_date)].append(variable)
                if shift.holiday_units:
                    employee_holiday_terms[employee.id].append(
                        shift.holiday_units * variable
                    )
                if shift.paid_leave_units:
                    employee_paid_terms[employee.id].append(
                        shift.paid_leave_units * variable
                    )
                if (
                    shift.code in AUTO_HALF_HOLIDAY_CODES
                    and shift.holiday_units == 1
                    and shift.paid_leave_units == 0
                ):
                    employee_half_holiday_vars[employee.id].append(variable)
                    if (
                        (employee.id, target_date) not in context.requests
                        and (employee.id, target_date) not in context.fixed_assignments
                    ):
                        auto_half_holiday_penalties.append(variable)
                        employee_auto_half_holiday_vars[employee.id].append(variable)
                if is_extra_early_shift(shift):
                    employee_extra_early_vars[employee.id].append(variable)
                if (
                    employee.primary_floor not in {Floor.COMMON, shift.floor}
                    and shift.floor not in {Floor.NONE, Floor.COMMON}
                ):
                    relief_penalties.append(50 * variable)
                elif employee.primary_floor == Floor.COMMON and shift.floor not in {
                    Floor.NONE,
                    Floor.COMMON,
                }:
                    relief_penalties.append(10 * variable)
                day_variables[(employee.id, target_date)].append(variable)
            if not day_variables[(employee.id, target_date)]:
                issue = _no_assignable_shift_issue(
                    context,
                    employee,
                    target_date,
                    phase=phase,
                )
                return _issue_result(issue, phase=phase, started=started)
            model.add_exactly_one(day_variables[(employee.id, target_date)])

    def var(employee_id: str, target_date: date, shift_id: str) -> cp_model.IntVar | None:
        return variables.get((employee_id, target_date, shift_id))

    rest_shift = shifts_by_code.get("REST") or shifts_by_code.get("SHIFT_REST")
    paid_shift = shifts_by_code.get("PAID") or shifts_by_code.get("SHIFT_PAID_LEAVE")
    if not rest_shift or not paid_shift:
        return SolveResult(
            status=SolverStatus.ERROR,
            message="公休または有休勤務区分がありません",
            phase=phase,
            elapsed_seconds=time.monotonic() - started,
        )

    def enforce_rest_after_requested_work(
        employee_id: str, day: date, shift_ids: set[str], night: cp_model.IntVar | None = None,
    ) -> None:
        following = day + timedelta(days=1)
        if following not in context.dates or requested_recovery_work(context, employee_id, following):
            return
        rest = var(employee_id, following, rest_shift.id)
        for shift_id in shift_ids:
            # A requested night starts its own mandatory post-night sequence.
            if shifts_by_id[shift_id].category == ShiftCategory.NIGHT:
                continue
            work = var(employee_id, day, shift_id)
            if work is not None:
                required = work if night is None else night + work - 1
                model.add(required <= (rest if rest is not None else 0))

    boundary_fixed: dict[tuple[str, date], str] = {}
    boundary_recovery_employees: set[str] = set()
    for employee in context.employees:
        previous_day = context.previous_assignments.get(
            (employee.id, context.period.start_date - timedelta(days=1))
        )
        two_days_before = context.previous_assignments.get(
            (employee.id, context.period.start_date - timedelta(days=2))
        )
        if previous_day and previous_day.shift_type.category == ShiftCategory.NIGHT:
            successor_id = previous_day.shift_type.successor_day1_id
            if successor_id:
                boundary_fixed[(employee.id, context.period.start_date)] = successor_id
        if two_days_before and two_days_before.shift_type.category == ShiftCategory.NIGHT:
            boundary_recovery_employees.add(employee.id)
        if previous_day and previous_day.is_after_night_work and not requested_recovery_work(context, employee.id, context.period.start_date):
            boundary_fixed[(employee.id, context.period.start_date)] = rest_shift.id
    if not context.has_previous_final_version:
        boundary_fixed.update(start_post_night_requests(context))

    for employee_id in boundary_recovery_employees:
        recovery_vars = [
            recovery_var
            for shift in (rest_shift, paid_shift)
            if (recovery_var := var(employee_id, context.period.start_date, shift.id)) is not None
        ]
        start = context.period.start_date
        explicit_work = requested_recovery_work(context, employee_id, start)
        for shift_id in explicit_work:
            work = var(employee_id, start, shift_id)
            if work is not None:
                recovery_vars.append(work)
        enforce_rest_after_requested_work(employee_id, start, explicit_work)
        model.add(sum(recovery_vars) == 1)

    for (employee_id, target_date), shift_id in boundary_fixed.items():
        boundary_var = var(employee_id, target_date, shift_id)
        if boundary_var is None:
            employee = employees_by_id[employee_id]
            shift = shifts_by_id.get(shift_id)
            if shift is None:
                issue = _inactive_shift_issue(
                    employee,
                    target_date,
                    shift_id,
                    code="BOUNDARY_SHIFT_UNAVAILABLE",
                )
                return _issue_result(issue, phase=phase, started=started)
            issue = _unavailable_shift_issue(
                context,
                employee,
                target_date,
                shift,
                code="BOUNDARY_SHIFT_UNAVAILABLE",
                phase=phase,
            )
            issue["suggestion"] = "前月確定版と対象期間初日の希望・禁止設定を確認してください。"
            return _issue_result(issue, phase=phase, started=started)
        model.add(boundary_var == 1)

    # Post-night shifts are derived states and cannot be selected without a matching prior night.
    for employee in context.employees:
        for target_date in context.dates:
            for post_shift in [
                shift
                for shift in context.shifts
                if shift.category == ShiftCategory.POST_NIGHT
            ]:
                post_var = var(employee.id, target_date, post_shift.id)
                if post_var is None:
                    continue
                if boundary_fixed.get((employee.id, target_date)) == post_shift.id:
                    continue
                previous_date = target_date - timedelta(days=1)
                predecessor_nights = [
                    night_var
                    for night_shift in context.shifts
                    if night_shift.category == ShiftCategory.NIGHT
                    and night_shift.successor_day1_id == post_shift.id
                    and (night_var := var(employee.id, previous_date, night_shift.id))
                    is not None
                ]
                model.add(post_var <= sum(predecessor_nights))

    # Employee-specific previous-day -> next-day prohibited combinations.
    for employee_id, preceding_shift_id, following_shift_id in context.sequence_bans:
        for target_date in context.dates:
            following_var = var(employee_id, target_date, following_shift_id)
            if following_var is None:
                continue
            previous_date = target_date - timedelta(days=1)
            if previous_date in context.dates:
                preceding_var = var(employee_id, previous_date, preceding_shift_id)
                if preceding_var is not None:
                    model.add(preceding_var + following_var <= 1)
            else:
                previous_assignment = context.previous_assignments.get(
                    (employee_id, previous_date)
                )
                if previous_assignment and previous_assignment.shift_type_id == preceding_shift_id:
                    model.add(following_var == 0)

    for (
        employee_id,
        preceding_shift_id,
        preceding_category,
        following_shift_id,
        following_category,
    ) in context.category_sequence_bans:
        preceding_shifts = [
            shift
            for shift in context.shifts
            if shift_matches_target(shift, preceding_shift_id, preceding_category)
        ]
        following_shifts = [
            shift
            for shift in context.shifts
            if shift_matches_target(shift, following_shift_id, following_category)
        ]
        for target_date in context.dates:
            previous_date = target_date - timedelta(days=1)
            for following_shift in following_shifts:
                following_var = var(employee_id, target_date, following_shift.id)
                if following_var is None:
                    continue
                if previous_date in context.dates:
                    for preceding_shift in preceding_shifts:
                        preceding_var = var(employee_id, previous_date, preceding_shift.id)
                        if preceding_var is not None:
                            model.add(preceding_var + following_var <= 1)
                else:
                    previous_assignment = context.previous_assignments.get(
                        (employee_id, previous_date)
                    )
                    previous_shift = (
                        context.shifts_by_id.get(previous_assignment.shift_type_id)
                        if previous_assignment
                        else None
                    )
                    if previous_shift and shift_matches_target(
                        previous_shift,
                        preceding_shift_id,
                        preceding_category,
                    ):
                        model.add(following_var == 0)

    # Fixed cells and requests are always hard constraints.
    for (employee_id, target_date), shift_id in context.fixed_assignments.items():
        fixed_var = var(employee_id, target_date, shift_id)
        if fixed_var is None:
            employee = employees_by_id[employee_id]
            shift = shifts_by_id.get(shift_id)
            if shift is None:
                issue = _inactive_shift_issue(
                    employee,
                    target_date,
                    shift_id,
                    code="FIXED_ASSIGNMENT_UNAVAILABLE",
                )
                return _issue_result(issue, phase=phase, started=started)
            request_item = context.requests.get((employee_id, target_date))
            issue = _unavailable_shift_issue(
                context,
                employee,
                target_date,
                shift,
                code="FIXED_ASSIGNMENT_UNAVAILABLE",
                phase=phase,
                explicit_request=is_explicit_shift_request(request_item, shift_id),
            )
            return _issue_result(issue, phase=phase, started=started)
        model.add(fixed_var == 1)

    for (employee_id, target_date), request_item in context.requests.items():
        override_key = (employee_id, target_date)
        if override_key in request_overrides:
            override_shift_id = request_overrides[override_key]
            if override_shift_id is None:
                continue
            requested_var = var(employee_id, target_date, override_shift_id)
            if requested_var is None:
                employee = employees_by_id[employee_id]
                shift = shifts_by_id.get(override_shift_id)
                issue = (
                    _unavailable_shift_issue(
                        context,
                        employee,
                        target_date,
                        shift,
                        code="REQUEST_OVERRIDE_UNAVAILABLE",
                        phase=phase,
                    )
                    if shift is not None
                    else _inactive_shift_issue(
                        employee,
                        target_date,
                        override_shift_id,
                        code="REQUEST_OVERRIDE_UNAVAILABLE",
                    )
                )
                return _issue_result(issue, phase=phase, started=started)
            model.add(requested_var == 1)
            continue
        if request_item.request_type == RequestType.OFF:
            requested_var = var(employee_id, target_date, rest_shift.id)
            if requested_var is not None:
                model.add(requested_var == 1)
        elif request_item.request_type == RequestType.PAID_LEAVE:
            target_shift_id = request_item.shift_type_id or paid_shift.id
            requested_var = var(employee_id, target_date, target_shift_id)
            if requested_var is None:
                issue = _unavailable_shift_issue(
                    context,
                    employees_by_id[employee_id],
                    target_date,
                    shifts_by_id[target_shift_id],
                    code="PAID_LEAVE_REQUEST_UNAVAILABLE",
                    phase=phase,
                )
                return _issue_result(issue, phase=phase, started=started)
            model.add(requested_var == 1)
        elif request_item.request_type == RequestType.SHIFT and request_item.shift_type_id:
            requested_var = var(employee_id, target_date, request_item.shift_type_id)
            if requested_var is None:
                issue = _unavailable_shift_issue(
                    context,
                    employees_by_id[employee_id],
                    target_date,
                    shifts_by_id[request_item.shift_type_id],
                    code="SHIFT_REQUEST_UNAVAILABLE",
                    phase=phase,
                    explicit_request=is_explicit_shift_request(
                        request_item, request_item.shift_type_id
                    ),
                )
                return _issue_result(issue, phase=phase, started=started)
            model.add(requested_var == 1)
        elif request_item.request_type == RequestType.GENERIC_NIGHT:
            night_vars = [
                variable
                for shift in context.shifts
                if shift.category == ShiftCategory.NIGHT
                and (variable := var(employee_id, target_date, shift.id)) is not None
            ]
            if not night_vars:
                employee = employees_by_id[employee_id]
                message = (
                    f"{employee.name} {target_date.isoformat()} 夜: "
                    "配置可能な夜勤勤務がありません。夜勤権限、所属、禁止設定を確認してください。"
                )
                return SolveResult(
                    status=SolverStatus.INFEASIBLE,
                    message=message,
                    constraint_issues=[
                        {
                            "code": "GENERIC_NIGHT_UNAVAILABLE",
                            "severity": "ERROR",
                            "employee_id": employee.id,
                            "employee_name": employee.name,
                            "target_date": target_date.isoformat(),
                            "shift_type_id": None,
                            "shift_symbol": "夜",
                            "restriction_type": "夜勤候補",
                            "reason": "配置可能な夜勤勤務がありません",
                            "message": message,
                            "suggestion": "夜勤権限、所属、禁止設定を確認してください。",
                        }
                    ],
                    phase=phase,
                    elapsed_seconds=time.monotonic() - started,
                )
            model.add(sum(night_vars) == 1)

    # Part-time weekly patterns. Non-pattern days are rest unless explicitly requested.
    for employee in context.employees:
        if employee.employment_type != EmploymentType.PART_TIME:
            continue
        for target_date in context.dates:
            if not employee.is_available(target_date):
                continue
            request_item = context.requests.get((employee.id, target_date))
            pattern = context.part_patterns.get((employee.id, target_date.weekday()))
            pattern_suppressed = (employee.id, target_date) in context.part_default_suppressions
            if pattern and not pattern_suppressed and not request_item:
                fixed_var = var(employee.id, target_date, pattern.shift_type_id)
                if fixed_var is None:
                    issue = _unavailable_shift_issue(
                        context,
                        employee,
                        target_date,
                        shifts_by_id[pattern.shift_type_id],
                        code="PART_PATTERN_UNAVAILABLE",
                        phase=phase,
                    )
                    return _issue_result(issue, phase=phase, started=started)
                model.add(fixed_var == 1)
            elif not request_item:
                model.add(var(employee.id, target_date, rest_shift.id) == 1)  # type: ignore[arg-type]

    # Exact staffing counts, including conditional part-time replacement slots.
    replacement_additions = part_replacement_additions(context)
    credited_shift_ids = {
        credited_id
        for shift in context.shifts
        if (credited_id := shift.credited_shift_id()) is not None
    }
    for key, (lower_bound, exact) in staffing_count_bounds(context, replacement_additions).items():
        credited_vars = countable_variables_by_date_credited.get(key, [])
        if exact:
            model.add(sum(credited_vars) == lower_bound)
        elif lower_bound:
            model.add(sum(credited_vars) >= lower_bound)

    for group in context.staffing_groups:
        group_vars = [
            variable
            for shift_id in group.member_shift_type_ids
            for variable in countable_variables_by_date_shift.get(
                (group.target_date, shift_id), []
            )
        ]
        if not group_vars and group.min_count > 0:
            if not soft_staffing_groups:
                return SolveResult(
                    status=SolverStatus.INFEASIBLE,
                    message=f"{group.target_date.isoformat()}の勤務グループ「{group.name}」を配置できる候補がありません",
                    phase=phase,
                    elapsed_seconds=time.monotonic() - started,
                )
        if soft_staffing_groups:
            shortage = model.new_int_var(
                0,
                max(0, group.min_count),
                f"staff_group_short_{group.rule_id}_{group.target_date.isoformat()}",
            )
            model.add(sum(group_vars) + shortage >= group.min_count)
            staffing_group_shortfall_penalties.append(shortage)
        else:
            model.add(sum(group_vars) >= group.min_count)

    # Replacement shifts can be configured as staffing-neutral; their conditional slot is still exact.
    for (target_date, shift_id), additional in replacement_additions.items():
        if shift_id in credited_shift_ids:
            continue
        credited_vars = countable_variables_by_date_shift.get((target_date, shift_id), [])
        model.add(sum(credited_vars) == additional)

    replacement_slots: dict[tuple[date, str], int] = defaultdict(int)
    for requirement in part_replacement_requirements(context):
        replacement_slots[requirement.target_date, requirement.shift_type_id] += requirement.required_count
        candidate_vars = [
            variable
            for employee_id, variable in countable_employee_variables_by_date_shift.get(
                (requirement.target_date, requirement.shift_type_id),
                [],
            )
            if employee_can_cover_part_replacement(
                employees_by_id[employee_id],
                requirement.marker,
            )
        ]
        if not candidate_vars and requirement.required_count > 0:
            return SolveResult(
                status=SolverStatus.INFEASIBLE,
                message=(
                    f"{requirement.target_date.isoformat()}の③/④不在に対する"
                    "遅F補充候補が不足しています"
                ),
                phase=phase,
                elapsed_seconds=time.monotonic() - started,
            )
        model.add(sum(candidate_vars) >= requirement.required_count)

    # A common-floor employee cannot fill both floor slots at once.
    for slot, count in replacement_slots.items():
        if count > 1:
            model.add(sum(
                variable
                for eid, variable in countable_employee_variables_by_date_shift.get(slot, [])
                if employee_can_cover_part_replacement(employees_by_id[eid], "34")
            ) >= count)

    replacements = [s for s in context.shifts if is_part_replacement_shift(s)]
    for employee in context.employees:
        for target_date in context.dates:
            for replacement_shift in replacements:
                replacement_var = var(employee.id, target_date, replacement_shift.id)
                if replacement_var is None:
                    continue
                if employee.employment_type != EmploymentType.FULL_TIME:
                    model.add(replacement_var == 0)
                elif replacement_shift.floor in {Floor.FLOOR_3, Floor.FLOOR_4}:
                    if employee.primary_floor not in {replacement_shift.floor, Floor.COMMON}:
                        model.add(replacement_var == 0)

    for employee in context.employees:
        start_post_shift_id = boundary_fixed.get((employee.id, context.period.start_date))
        if not start_post_shift_id:
            continue
        start_post_shift = context.shifts_by_id.get(start_post_shift_id)
        if not start_post_shift or start_post_shift.category != ShiftCategory.POST_NIGHT:
            continue
        day2 = context.period.start_date + timedelta(days=1)
        day3 = context.period.start_date + timedelta(days=2)
        if day2 not in context.dates:
            continue
        allowed_day2: list[cp_model.IntVar] = []
        for recovery_shift_id in sorted(night_recovery_shift_ids(context, employee, day2, phase)):
            recovery_var = var(employee.id, day2, recovery_shift_id)
            if recovery_var is not None:
                allowed_day2.append(recovery_var)
        request_day2 = context.requests.get((employee.id, day2))
        explicit_work = recovery_override_ids(context, employee.id, day2)
        if explicit_work:
            enforce_rest_after_requested_work(employee.id, day2, explicit_work)
        elif employee.can_after_night_work and request_day2 and request_day2.shift_type_id:
            requested_shift = context.shifts_by_id[request_day2.shift_type_id]
            if requested_shift.category in {
                ShiftCategory.EARLY,
                ShiftCategory.DAY,
                ShiftCategory.LATE,
            }:
                requested_var = var(employee.id, day2, requested_shift.id)
                if requested_var is not None:
                    if day3 in context.dates:
                        day3_rest = var(employee.id, day3, rest_shift.id)
                        if day3_rest is not None:
                            model.add(requested_var <= day3_rest)
        elif employee.can_after_night_work and phase >= 4:
            for early_shift in [
                shift for shift in context.shifts if shift.category == ShiftCategory.EARLY
            ]:
                early_var = var(employee.id, day2, early_shift.id)
                if early_var is not None:
                    if day3 in context.dates:
                        day3_rest = var(employee.id, day3, rest_shift.id)
                        if day3_rest is not None:
                            model.add(early_var <= day3_rest)
                    relief_penalties.append(100 * early_var)
        if not allowed_day2:
            return SolveResult(
                status=SolverStatus.INFEASIBLE,
                message=f"{employee.name}の{day2.isoformat()}に明け翌日の休みを配置できません",
                phase=phase,
                elapsed_seconds=time.monotonic() - started,
            )
        model.add(sum(allowed_day2) == 1)

    for employee in context.employees:
        setting = context.settings[employee.id]
        holiday_terms: list[cp_model.LinearExpr] = list(employee_holiday_terms[employee.id])
        paid_terms: list[cp_model.LinearExpr] = list(employee_paid_terms[employee.id])
        night_terms: list[cp_model.IntVar] = list(
            employee_category_vars[(employee.id, ShiftCategory.NIGHT)]
        )
        half_holiday_terms: list[cp_model.IntVar] = list(
            employee_half_holiday_vars[employee.id]
        )

        holiday_target_units = holiday_target_overrides.get(
            employee.id,
            setting.holiday_target_units,
        )
        if enforces_holiday_target(employee):
            model.add(sum(holiday_terms) == holiday_target_units)
        model.add(sum(half_holiday_terms) <= MAX_HALF_HOLIDAY_ASSIGNMENTS)
        model.add(
            sum(employee_auto_half_holiday_vars[employee.id])
            <= auto_half_holiday_limit(context, employee, holiday_target_units)
        )
        effective_paid_target = max(
            setting.paid_leave_target_units,
            _fixed_paid_leave_units_for_employee(context, employee.id),
        )
        model.add(sum(paid_terms) <= effective_paid_target)
        paid_shortfall = model.new_int_var(0, effective_paid_target, f"paid_short_{employee.code}")
        model.add(paid_shortfall == effective_paid_target - sum(paid_terms))
        paid_shortfalls.append(paid_shortfall)

        requested_night_count = sum(
            1
            for (request_employee_id, _), item in context.requests.items()
            if request_employee_id == employee.id
            and (
                item.request_type == RequestType.GENERIC_NIGHT
                or (
                    item.shift_type_id
                    and context.shifts_by_id[item.shift_type_id].category == ShiftCategory.NIGHT
                )
            )
        )
        effective_night_max = max(employee.night_max, requested_night_count)
        model.add(sum(night_terms) <= effective_night_max)
        if diagnostic_night_limits and employee.id in diagnostic_night_limits:
            original_limit = max(diagnostic_night_limits[employee.id], requested_night_count)
            excess = model.new_int_var(0, len(context.dates), f"night_excess_{employee.code}")
            model.add(excess >= sum(night_terms) - original_limit)
            night_excess.append(excess)
        deviation = model.new_int_var(0, 31, f"night_dev_{employee.code}")
        model.add_abs_equality(deviation, sum(night_terms) - employee.night_target)
        night_deviations.append(deviation)

        max_consecutive = (
            setting.max_consecutive_days_override
            or employee.max_consecutive_days
            or context.period.default_max_consecutive_days
        )
        preceding_consecutive = 0
        cursor = context.period.start_date - timedelta(days=1)
        while True:
            previous = context.previous_assignments.get((employee.id, cursor))
            if not previous or not previous.shift_type.counts_as_work_day:
                break
            preceding_consecutive += 1
            cursor -= timedelta(days=1)
        remaining_before_rest = max_consecutive - preceding_consecutive
        if 0 <= remaining_before_rest < len(context.dates):
            initial_window = context.dates[: remaining_before_rest + 1]
            initial_work = [
                candidate
                for target_date in initial_window
                for candidate in employee_date_work_vars.get((employee.id, target_date), [])
            ]
            model.add(sum(initial_work) <= max(0, remaining_before_rest))
        for start_index in range(0, len(context.dates) - max_consecutive):
            window = context.dates[start_index : start_index + max_consecutive + 1]
            work_terms = [
                candidate
                for target_date in window
                for candidate in employee_date_work_vars.get((employee.id, target_date), [])
            ]
            model.add(sum(work_terms) <= max_consecutive)

        # Disallow automatically generated 3+ consecutive non-working days for full-time staff.
        # Part-time weekly defaults may intentionally contain long fixed rests.
        if employee.employment_type == EmploymentType.FULL_TIME:
            protected_non_work_by_date = protected_non_work_shift_ids_by_date(
                context,
                employee.id,
                rest_shift_id=rest_shift.id,
                paid_shift_id=paid_shift.id,
            )
            for index in range(len(context.dates) - 2):
                triple = context.dates[index : index + 3]
                rest_indicators: list[cp_model.IntVar] = []
                auto_rest_indicators: list[cp_model.IntVar] = []
                for target_date in triple:
                    rest_indicator = model.new_bool_var(
                        f"non_work_{employee.code}_{target_date.isoformat()}_{index}"
                    )
                    non_work_vars = employee_date_non_work_vars.get(
                        (employee.id, target_date),
                        [],
                    )
                    model.add(rest_indicator == sum(non_work_vars))
                    rest_indicators.append(rest_indicator)
                    protected_shift_ids = protected_non_work_by_date.get(target_date, set())
                    protected_non_work_vars = [
                        candidate
                        for shift_id in protected_shift_ids
                        if (candidate := var(employee.id, target_date, shift_id)) is not None
                    ]
                    auto_rest_indicator = model.new_bool_var(
                        f"auto_non_work_{employee.code}_{target_date.isoformat()}_{index}"
                    )
                    model.add(
                        auto_rest_indicator == rest_indicator - sum(protected_non_work_vars)
                    )
                    auto_rest_indicators.append(auto_rest_indicator)
                all_non_work = model.new_bool_var(
                    f"all_non_work_{employee.code}_{index}"
                )
                model.add(sum(rest_indicators) == 3).only_enforce_if(all_non_work)
                model.add(sum(rest_indicators) <= 2).only_enforce_if(all_non_work.Not())
                model.add(sum(auto_rest_indicators) == 0).only_enforce_if(all_non_work)

                middle_work = employee_date_work_vars.get((employee.id, triple[1]), [])
                isolated = model.new_bool_var(f"isolated_{employee.code}_{index}")
                # Keep the score exact even during the feasibility-only first pass.
                if not optimize and control and control.first_solution:
                    model.add(isolated <= rest_indicators[0])
                    model.add(isolated <= sum(middle_work))
                    model.add(isolated <= rest_indicators[2])
                model.add(
                    isolated
                    >= rest_indicators[0] + sum(middle_work) + rest_indicators[2] - 2
                )
                soft_penalties.append(10 * isolated)

        # Night succession and optional after-night work.
        for target_date in context.dates:
            for night_shift in [
                shift for shift in context.shifts if shift.category == ShiftCategory.NIGHT
            ]:
                night_var = var(employee.id, target_date, night_shift.id)
                if night_var is None:
                    continue
                day1 = target_date + timedelta(days=1)
                day2 = target_date + timedelta(days=2)
                day3 = target_date + timedelta(days=3)
                if day1 in context.dates and night_shift.successor_day1_id:
                    successor = var(employee.id, day1, night_shift.successor_day1_id)
                    if successor is None:
                        model.add(night_var == 0)
                    else:
                        model.add(successor >= night_var)
                if day2 in context.dates:
                    allowed_day2: list[cp_model.IntVar] = []
                    for recovery_shift_id in sorted(night_recovery_shift_ids(context, employee, day2, phase)):
                        recovery_var = var(employee.id, day2, recovery_shift_id)
                        if recovery_var is not None:
                            allowed_day2.append(recovery_var)
                    request_day2 = context.requests.get((employee.id, day2))
                    explicit_work = recovery_override_ids(context, employee.id, day2)
                    if explicit_work:
                        enforce_rest_after_requested_work(employee.id, day2, explicit_work, night_var)
                    elif (
                        employee.can_after_night_work
                        and request_day2
                        and request_day2.shift_type_id
                    ):
                        requested_shift = context.shifts_by_id[request_day2.shift_type_id]
                        if requested_shift.category in {
                            ShiftCategory.EARLY,
                            ShiftCategory.DAY,
                            ShiftCategory.LATE,
                        }:
                            requested_var = var(employee.id, day2, requested_shift.id)
                            if requested_var is not None:
                                if day3 in context.dates:
                                    day3_rest = var(employee.id, day3, rest_shift.id)
                                    if day3_rest is not None:
                                        model.add(night_var + requested_var - 1 <= day3_rest)
                    elif employee.can_after_night_work and phase >= 4:
                        for early_shift in [
                            shift
                            for shift in context.shifts
                            if shift.category == ShiftCategory.EARLY
                        ]:
                            early_var = var(employee.id, day2, early_shift.id)
                            if early_var is not None:
                                after_night = model.new_bool_var(
                                    f"after_night_{employee.code}_{target_date.isoformat()}_"
                                    f"{early_shift.code}"
                                )
                                model.add(after_night <= night_var)
                                model.add(after_night <= early_var)
                                model.add(after_night >= night_var + early_var - 1)
                                if day3 in context.dates:
                                    day3_rest = var(employee.id, day3, rest_shift.id)
                                    if day3_rest is not None:
                                        model.add(night_var + early_var - 1 <= day3_rest)
                                relief_penalties.append(100 * after_night)
                    model.add(sum(allowed_day2) >= night_var)

        extra_early_terms = employee_extra_early_vars.get(employee.id, [])
        if extra_early_terms:
            model.add(sum(extra_early_terms) <= employee.extra_early_max)
            relief_penalties.extend(200 * variable for variable in extra_early_terms)

    # Fairness uses availability-normalized pairwise differences for comparable employees.
    groups: dict[tuple[Any, ...], list[Employee]] = defaultdict(list)
    for employee in context.employees:
        groups[(employee.primary_floor, employee.employment_type)].append(employee)
    fairness_penalties: list[cp_model.IntVar] = []
    availability = {e.id: sum(e.is_available(d) for d in context.dates) for e in context.employees}
    # At most 31 days: all pairwise differences fit the original 31*31 bound.
    score_preview = bool(control and control.first_solution)
    preview_differences = []
    for group in groups.values() if optimize or score_preview or len(context.dates) > 31 else ():
        if len(group) < 2:
            continue
        for category in (
            ShiftCategory.EARLY,
            ShiftCategory.DAY,
            ShiftCategory.LATE,
            ShiftCategory.NIGHT,
        ):
            counts = {e.id: sum(employee_category_vars[(e.id, category)]) for e in group}
            for left_index, left in enumerate(group):
                for right in group[left_index + 1 :]:
                    left_available = availability[left.id]
                    right_available = availability[right.id]
                    left_count = counts[left.id]
                    right_count = counts[right.id]
                    if not optimize and len(context.dates) <= 31:
                        preview_differences.append(left_count * right_available - right_count * left_available)
                        continue
                    difference = model.new_int_var(
                        0, 31 * 31, f"fair_{left.code}_{right.code}_{category.value}"
                    )
                    model.add_abs_equality(
                        difference,
                        left_count * right_available - right_count * left_available,
                    )
                    fairness_penalties.append(difference)

    change_penalties: list[cp_model.LinearExpr] = []
    for (employee_id, target_date), preferred_shift_id in preferred_assignments.items():
        if (employee_id, target_date) in context.fixed_assignments:
            continue
        preferred_var = var(employee_id, target_date, preferred_shift_id)
        if preferred_var is not None:
            change_penalties.append(1 - preferred_var)

    if optimize or score_preview:
        objective = (
            sum(relief_penalties) * 1_000_000
            + sum(auto_half_holiday_penalties) * 500_000
            + sum(paid_shortfalls) * 100_000
            + sum(soft_penalties) * 1_000
            + sum(night_deviations) * 100
            + sum(change_penalties) * change_penalty_weight
            + sum(staffing_group_shortfall_penalties) * staffing_group_shortfall_weight
            + sum(fairness_penalties)
        )
        if optimize:
            model.minimize(objective)
    if night_excess:
        model.minimize(sum(night_excess))

    for (employee_id, target_date), shift_id in solver_hints.items():
        if var(employee_id, target_date, shift_id) is None:
            continue
        for shift in context.shifts:
            hint_var = var(employee_id, target_date, shift.id)
            if hint_var is not None:
                model.add_hint(hint_var, 1 if shift.id == shift_id else 0)

    model_build_seconds = time.monotonic() - started
    worker_count = _resolve_worker_count(solver_worker_count)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(1.0, time_limit_seconds)
    solver.parameters.num_search_workers = worker_count
    solver.parameters.random_seed = 20260615
    solver.parameters.log_search_progress = False
    if progress_callback:
        progress_callback(
            {
                "event": "search",
                "phase": phase,
                "message": f"第{phase}段階を探索中",
                "time_budget_seconds": float(time_limit_seconds),
                "optimize": optimize,
                "variable_count": len(variables),
                "worker_count": worker_count,
            }
        )
    solve_started = time.monotonic()
    callback = None
    if control:
        control.check()
        control.solver = solver
        if optimize and control.first_solution and not control.preview:
            class FirstSolution(cp_model.CpSolverSolutionCallback):
                sent = False

                def on_solution_callback(self):
                    if self.sent or control.stopped.is_set():
                        return
                    self.sent = True
                    assignments = {(eid, day): sid for (eid, day, sid), var in variables.items()
                                   if self.value(var)}
                    control.first_solution(context.input_fingerprint, SolveResult(
                        status=SolverStatus.FEASIBLE_TIMEOUT, assignments=assignments,
                        objective=self.objective_value, phase=phase,
                        elapsed_seconds=time.monotonic() - started,
                    ))
            callback = FirstSolution()
    try:
        status = solver.solve(model, callback) if callback else solver.solve(model)
    finally:
        if control:
            control.solver = None
            control.check()
    solver_seconds = time.monotonic() - solve_started
    elapsed = time.monotonic() - started
    if status in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
        if optimize:
            result_status = (
                SolverStatus.SUCCESS
                if status == cp_model.OPTIMAL
                else SolverStatus.FEASIBLE_TIMEOUT
            )
        else:
            result_status = SolverStatus.FEASIBLE_TIMEOUT
        assignments: dict[tuple[str, date], str] = {}
        for (employee_id, target_date, shift_id), variable in variables.items():
            if solver.value(variable):
                assignments[(employee_id, target_date)] = shift_id
        staffing_group_shortfalls = (
            _staffing_group_shortfalls(context, assignments) if soft_staffing_groups else []
        )
        return SolveResult(
            status=result_status,
            assignments=assignments,
            extra_early=set(),
            staffing_group_shortfalls=staffing_group_shortfalls,
            objective=(solver.objective_value if optimize else
                       solver.value(objective) + sum(abs(solver.value(d)) for d in preview_differences)
                       if score_preview else None),
            elapsed_seconds=elapsed,
            model_build_seconds=model_build_seconds,
            solver_seconds=solver_seconds,
            variable_count=len(variables),
            worker_count=worker_count,
            phase=phase,
        )
    if status == cp_model.INFEASIBLE:
        return SolveResult(
            status=SolverStatus.INFEASIBLE,
            elapsed_seconds=elapsed,
            model_build_seconds=model_build_seconds,
            solver_seconds=solver_seconds,
            variable_count=len(variables),
            worker_count=worker_count,
            phase=phase,
        )
    return SolveResult(
        status=SolverStatus.UNKNOWN_TIMEOUT,
        elapsed_seconds=elapsed,
        model_build_seconds=model_build_seconds,
        solver_seconds=solver_seconds,
        variable_count=len(variables),
        worker_count=worker_count,
        phase=phase,
    )


def solve_with_relief_stages(
    context: SchedulingContext,
    *,
    time_limit_seconds: float,
    request_overrides: dict[tuple[str, date], str | None] | None = None,
    preferred_assignments: dict[tuple[str, date], str] | None = None,
    change_penalty_weight: int = 500,
    holiday_target_overrides: dict[str, int] | None = None,
    soft_staffing_groups: bool = False,
    staffing_group_shortfall_weight: int = 50,
    solver_worker_count: int | None = None,
    solver_hints: dict[tuple[str, date], str] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> SolveResult:
    started = time.monotonic()
    last_result = SolveResult(status=SolverStatus.UNKNOWN_TIMEOUT)
    total_model_build_seconds = 0.0
    total_solver_seconds = 0.0

    def record_phase(result: SolveResult) -> SolveResult:
        nonlocal total_model_build_seconds, total_solver_seconds
        total_model_build_seconds += result.model_build_seconds
        total_solver_seconds += result.solver_seconds
        result.model_build_seconds = total_model_build_seconds
        result.solver_seconds = total_solver_seconds
        result.elapsed_seconds = time.monotonic() - started
        return result

    from shift_planner.services.search_control import active_search
    control = active_search.get()
    for phase in range(1, 6):
        remaining = time_limit_seconds - (time.monotonic() - started)
        if remaining <= 0:
            last_result.elapsed_seconds = time.monotonic() - started
            return last_result
        phase_budget = max(1.0, remaining / (6 - phase))
        first = None
        if control and control.first_solution and phase_budget >= 3:
            # A bounded feasibility pass supplies the first version and a warm start.
            pass_started = time.monotonic()
            candidate = record_phase(solve_context(
                context, phase=phase, time_limit_seconds=min(4, phase_budget / 3),
                solver_worker_count=solver_worker_count, solver_hints=solver_hints,
                optimize=False, progress_callback=progress_callback,
            ))
            if candidate.status == SolverStatus.INFEASIBLE:
                last_result = candidate
                continue
            if candidate.objective is not None:
                first = candidate
                control.first_solution(context.input_fingerprint, first)
                solver_hints = first.assignments
            phase_budget = max(1, phase_budget - (time.monotonic() - pass_started))
        last_result = record_phase(
            solve_context(
                context,
                phase=phase,
                time_limit_seconds=phase_budget,
                request_overrides=request_overrides,
                preferred_assignments=preferred_assignments,
                change_penalty_weight=change_penalty_weight,
                holiday_target_overrides=holiday_target_overrides,
                soft_staffing_groups=soft_staffing_groups,
                staffing_group_shortfall_weight=staffing_group_shortfall_weight,
                solver_worker_count=solver_worker_count,
                solver_hints=solver_hints,
                progress_callback=progress_callback,
            )
        )
        if last_result.status in {
            SolverStatus.SUCCESS,
            SolverStatus.FEASIBLE_TIMEOUT,
        }:
            return last_result
        if first is not None:
            first.elapsed_seconds = time.monotonic() - started
            first.model_build_seconds = total_model_build_seconds
            first.solver_seconds = total_solver_seconds
            return first
        if last_result.status == SolverStatus.UNKNOWN_TIMEOUT:
            remaining = time_limit_seconds - (time.monotonic() - started)
            if remaining > 0:
                feasibility_result = record_phase(
                    solve_context(
                        context,
                        phase=phase,
                        time_limit_seconds=remaining,
                        request_overrides=request_overrides,
                        preferred_assignments=preferred_assignments,
                        change_penalty_weight=change_penalty_weight,
                        holiday_target_overrides=holiday_target_overrides,
                        soft_staffing_groups=soft_staffing_groups,
                        staffing_group_shortfall_weight=staffing_group_shortfall_weight,
                        solver_worker_count=solver_worker_count,
                        solver_hints=solver_hints,
                        optimize=False,
                        progress_callback=progress_callback,
                    )
                )
                if feasibility_result.status in {
                    SolverStatus.SUCCESS,
                    SolverStatus.FEASIBLE_TIMEOUT,
                }:
                    return feasibility_result
                last_result = feasibility_result
        if last_result.status == SolverStatus.ERROR:
            return last_result
    last_result.elapsed_seconds = time.monotonic() - started
    return last_result


def _assignment_source(context: SchedulingContext, employee_id: str, target_date: date) -> AssignmentSource:
    if (employee_id, target_date) in context.fixed_assignments:
        return AssignmentSource.FIXED
    if (employee_id, target_date) in context.requests:
        return AssignmentSource.REQUEST
    return AssignmentSource.GENERATED


def _save_result(
    context: SchedulingContext,
    result: SolveResult,
    reason: str,
    *,
    relaxations: list[dict[str, Any]] | None = None,
) -> ScheduleVersion:
    session = get_session()
    version_number = (
        session.scalar(
            select(func.max(ScheduleVersion.version_number)).where(
                ScheduleVersion.period_id == context.period.id
            )
        )
        or 0
    ) + 1
    result_relaxations = [{"relief_phase": result.phase}]
    if relaxations:
        result_relaxations.extend(relaxations)
    if result.staffing_group_shortfalls:
        result_relaxations.extend(
            {"type": "staffing_group_shortfall", **item}
            for item in result.staffing_group_shortfalls
        )
    version = ScheduleVersion(
        period_id=context.period.id,
        version_number=version_number,
        status=VersionStatus.DRAFT,
        reason=reason,
        solver_status=result.status,
        solver_seconds=result.elapsed_seconds,
        relaxations=result_relaxations,
        input_fingerprint=context.input_fingerprint,
        condition_snapshot=context.condition_snapshot,
    )
    session.add(version)
    session.flush()
    shifts_by_id = context.shifts_by_id
    employees_by_id = {item.id: item for item in context.employees}
    for (employee_id, target_date), shift_id in result.assignments.items():
        shift = shifts_by_id[shift_id]
        employee = employees_by_id[employee_id]
        previous_night = result.assignments.get((employee_id, target_date - timedelta(days=2)))
        is_after_night = bool(
            previous_night
            and shifts_by_id[previous_night].category == ShiftCategory.NIGHT
            and shift.category in {ShiftCategory.EARLY, ShiftCategory.DAY, ShiftCategory.LATE}
        )
        session.add(
            Assignment(
                version_id=version.id,
                employee_id=employee_id,
                target_date=target_date,
                shift_type_id=shift_id,
                symbol_snapshot=shift.symbol,
                source=_assignment_source(context, employee_id, target_date),
                is_manual_fixed=(employee_id, target_date) in context.manual_fixed_assignments,
                is_extra_early=(employee_id, target_date) in result.extra_early,
                is_cross_floor=(
                    shift.floor not in {Floor.NONE, Floor.COMMON, employee.primary_floor}
                    and employee.primary_floor != Floor.COMMON
                ),
                is_part_replacement=is_part_replacement_shift(shift),
                is_after_night_work=is_after_night,
            )
        )
    session.flush()

    from shift_planner.services.validator import validate_assignment_map

    allowed_group_shortfalls = {
        (item["rule_id"], date.fromisoformat(item["target_date"])): item["shortage_count"]
        for item in result.staffing_group_shortfalls
    }
    errors, warnings = validate_assignment_map(
        context,
        result.assignments,
        result.extra_early,
        allowed_staffing_group_shortfalls=allowed_group_shortfalls,
    )
    if errors:
        session.rollback()
        raise RuntimeError("生成結果の独立検証に失敗しました: " + "; ".join(errors))
    for warning in warnings:
        session.add(ScheduleWarning(version_id=version.id, **warning))
    if warnings and result.status == SolverStatus.SUCCESS:
        version.solver_status = SolverStatus.SUCCESS_WITH_WARNINGS
    session.commit()
    return version


def generate_schedule(
    period_id: str,
    *,
    time_limit_seconds: int = 300,
    fixed_assignments: dict[tuple[str, date], str] | None = None,
    manual_fixed_assignments: set[tuple[str, date]] | None = None,
    request_overrides: dict[tuple[str, date], str | None] | None = None,
    preferred_assignments: dict[tuple[str, date], str] | None = None,
    change_penalty_weight: int = 500,
    holiday_target_overrides: dict[str, int] | None = None,
    staffing_group_relaxations: dict[tuple[str, date], int] | None = None,
    soft_staffing_groups: bool = False,
    staffing_group_shortfall_weight: int = 50,
    relaxations: list[dict[str, Any]] | None = None,
    save: bool = True,
    reason: str = "自動生成",
    solver_worker_count: int | None = None,
    solver_hints: dict[tuple[str, date], str] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    session = get_session()
    ensure_period_employee_settings(session, period_id)
    try:
        context = load_context(
            session,
            period_id,
            fixed_assignments=fixed_assignments,
            manual_fixed_assignments=manual_fixed_assignments,
            holiday_target_overrides=holiday_target_overrides,
            staffing_group_relaxations=staffing_group_relaxations,
        )
    except SchedulingInputError as error:
        return {"status": SolverStatus.ERROR.value, "errors": error.messages}
    if solver_hints is None:
        solver_hints = _latest_assignment_hints(period_id)
    result = solve_with_relief_stages(
        context,
        time_limit_seconds=time_limit_seconds,
        request_overrides=request_overrides,
        preferred_assignments=preferred_assignments,
        change_penalty_weight=change_penalty_weight,
        holiday_target_overrides=holiday_target_overrides,
        soft_staffing_groups=soft_staffing_groups,
        staffing_group_shortfall_weight=staffing_group_shortfall_weight,
        solver_worker_count=solver_worker_count,
        solver_hints=solver_hints,
        progress_callback=progress_callback,
    )
    response: dict[str, Any] = {
        "status": result.status.value,
        "phase": result.phase,
        "elapsed_seconds": round(result.elapsed_seconds, 3),
        "message": result.message,
        "performance": _performance_payload(result),
    }
    if result.constraint_issues:
        response["constraint_issues"] = result.constraint_issues
    if result.staffing_group_shortfalls:
        response["staffing_group_shortfalls"] = result.staffing_group_shortfalls
    if result.status in {SolverStatus.SUCCESS, SolverStatus.FEASIBLE_TIMEOUT}:
        from shift_planner.services.staffing_overrides import staffing_warnings

        response["staffing_warnings"] = staffing_warnings(context)
        from shift_planner.services.search_control import active_search
        search = active_search.get()
        if save and search and search.preview.get("version"):
            search.check()
            response["version"] = search.preview["version"]
            response["performance"]["save_validate_seconds"] = search.preview["save_seconds"]
            response["performance"]["solver_seconds"] = max(0, round(min(
                result.solver_seconds, result.elapsed_seconds - result.model_build_seconds
                - search.preview["save_seconds"]
            ), 3))
            if (result.objective is not None and result.objective < search.preview["objective"]
                    and result.assignments != search.initial):
                from shift_planner.services.validator import validate_assignment_map
                if not validate_assignment_map(context, result.assignments, result.extra_early)[0]:
                    search.improvement = result
                    response["improvement_available"] = True
                    response["changed_cells"] = sum(
                        sid != search.initial.get(key) for key, sid in result.assignments.items()
                    )
        elif save:
            save_started = time.monotonic()
            try:
                if progress_callback:
                    progress_callback(
                        {
                            "event": "saving",
                            "message": "生成結果を保存中",
                            "time_budget_seconds": 5.0,
                        }
                    )
                version = _save_result(context, result, reason, relaxations=relaxations)
            except RuntimeError as error:
                return {
                    "status": SolverStatus.ERROR.value,
                    "errors": [str(error)],
                    "performance": _performance_payload(
                        result,
                        save_validate_seconds=time.monotonic() - save_started,
                    ),
                }
            response["performance"] = _performance_payload(
                result,
                save_validate_seconds=time.monotonic() - save_started,
            )
            if progress_callback:
                progress_callback({"event": "saved", "message": "生成結果を保存しました"})
            response["version"] = version.to_dict()
        else:
            response["feasible"] = True
            response["assignments"] = result.assignments
    return response
