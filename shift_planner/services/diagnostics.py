from __future__ import annotations

import itertools
import math
import time
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import date
from typing import Any

from shift_planner.db import get_session
from shift_planner.domain import RequestType, ShiftCategory, SolverStatus
from shift_planner.services.period_settings import ensure_period_employee_settings
from shift_planner.services.search_control import active_search, publish, publish_finding, publish_repair
from shift_planner.services.precheck import precheck_context, suggestions_from_precheck
from shift_planner.services.restrictions import is_shift_allowed
from shift_planner.services.scheduling_context import (
    SchedulingInputError,
    load_context,
    part_replacement_sources,
)
from shift_planner.services.simultaneous_staffing import staffing_candidate, saturated_staffing, simultaneous_staffing_summary
from shift_planner.services.solver import solve_context, staffing_count_bounds
from shift_planner.services.diagnostic_repairs import PAID_REQUEST, changed_context, probe_repairs
from shift_planner.services.validator import validate_assignment_map

DIAGNOSTIC_TIME_LIMIT_SECONDS = 300.0


def _candidate_shifts(context: Any, employee_id: str, target_date: date) -> list[str | None]:
    candidates: list[str | None] = [None]
    employee = next((item for item in context.employees if item.id == employee_id), None)
    if not employee:
        return candidates
    for shift in context.shifts:
        if is_shift_allowed(context, employee, target_date, shift, request_mode=True):
            candidates.append(shift.id)
    return candidates


def _ordered_candidate_shifts(
    context: Any,
    employee_id: str,
    target_date: date,
    current_shift_id: str | None,
) -> list[str | None]:
    """Return diagnostic alternatives with intent-preserving shifts first."""
    candidates = _candidate_shifts(context, employee_id, target_date)
    current_shift = context.shifts_by_id.get(current_shift_id) if current_shift_id else None

    def priority(shift_id: str | None) -> tuple[int, int, str]:
        if shift_id is None:
            return (0, 0, "")
        shift = context.shifts_by_id.get(shift_id)
        if shift is None:
            return (5, 0, shift_id)
        same_category = current_shift is not None and shift.category == current_shift.category
        same_floor = current_shift is not None and shift.floor == current_shift.floor
        if same_category and same_floor:
            group = 1
        elif same_category:
            group = 2
        elif same_floor:
            group = 3
        else:
            group = 4
        return (group, int(getattr(shift, "display_order", 0)), shift.id)

    return sorted(candidates, key=priority)


def _safe_symbol(context: Any, shift_id: str) -> str:
    shift = context.shifts_by_id.get(shift_id)
    return shift.symbol if shift else shift_id


def _request_label(context: Any, request_item: Any) -> str:
    if request_item.request_type == RequestType.SHIFT and request_item.shift_type_id:
        return _safe_symbol(context, request_item.shift_type_id)
    labels = {
        RequestType.OFF: "休",
        RequestType.PAID_LEAVE: "有休",
        RequestType.GENERIC_NIGHT: "夜",
    }
    return labels.get(request_item.request_type, request_item.request_type.value)


def _remaining_seconds(started: float, limit_seconds: float) -> float:
    return limit_seconds - (time.monotonic() - started)


def _is_feasible_status(status: SolverStatus) -> bool:
    return status in {SolverStatus.SUCCESS, SolverStatus.FEASIBLE_TIMEOUT}


def _run_probe(context: Any, *, started: float, limit_seconds: float, seconds: float) -> bool:
    remaining = _remaining_seconds(started, limit_seconds)
    if remaining <= 1:
        return False
    # Diagnosis only needs a feasible solution. Starting directly from the most
    # permissive phase avoids spending the whole diagnostic budget in phase 1.
    result = solve_context(
        context,
        phase=5,
        time_limit_seconds=min(seconds, remaining),
        optimize=False,
    )
    return _is_feasible_status(result.status) and not validate_assignment_map(
        context, result.assignments, result.extra_early
    )[0]


def _is_explicit_request(request_item: Any) -> bool:
    return str(getattr(request_item, "source", "")).upper() in {"UI", "EXCEL"}


def _request_conflict_item(context: Any, key: tuple[str, date], request_item: Any) -> dict[str, Any]:
    employee = next((item for item in context.employees if item.id == key[0]), None)
    return {
        "employee_id": key[0],
        "employee_name": employee.name if employee else key[0],
        "target_date": key[1].isoformat(),
        "request_type": request_item.request_type.value,
        "shift_type_id": request_item.shift_type_id,
        "shift_symbol": _request_label(context, request_item),
    }


def _explicit_request_conflict_diagnostic(
    context: Any,
    *,
    started: float,
    limit_seconds: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], bool]:
    explicit = sorted(
        (
            (key, request_item)
            for key, request_item in context.requests.items()
            if _is_explicit_request(request_item)
        ),
        key=lambda item: (item[0][1], item[0][0]),
    )
    if not explicit or _remaining_seconds(started, limit_seconds) <= 2:
        return [], [], [], _remaining_seconds(started, limit_seconds) <= 1

    explicit_keys = {key for key, _ in explicit}
    repair_reserve_seconds = min(120.0, max(10.0, limit_seconds * 0.4))
    without_explicit = replace(
        context,
        requests={
            key: request_item
            for key, request_item in context.requests.items()
            if key not in explicit_keys
        },
    )
    checked = [{
        "type": "EXPLICIT_REQUEST_SET",
        "request_count": len(explicit),
        "message": f"明示希望{len(explicit)}件を診断上だけ外した場合の生成可否を確認",
    }]
    if not _run_probe(
        without_explicit,
        started=started,
        limit_seconds=limit_seconds,
        seconds=12,
    ):
        return [], [], checked, _remaining_seconds(started, limit_seconds) <= 1

    def show_verified_scope(keys):
        days = [key[1] for key in keys]
        publish(
            stage="競合する勤務希望を絞り込み中",
            finding=f"{min(days)}〜{max(days)}の明示希望{len(keys)}件を診断上だけ外すと生成できました。希望は変更していません。",
        )

    show_verified_scope(explicit_keys)
    # The whole explicit set is now proven to participate in the conflict. Probe
    # calendar blocks next so the UI can point to a concrete period instead of
    # returning only a timeout message.
    dates = list(context.dates)
    chunk_size = max(1, math.ceil(len(dates) / 4))
    windows = [dates[index:index + chunk_size] for index in range(0, len(dates), chunk_size)]
    def probe_window(window: list[date]) -> bool:
        if _remaining_seconds(started, limit_seconds) <= 2:
            return False
        window_dates = set(window)
        window_keys = {key for key in explicit_keys if key[1] in window_dates}
        if not window_keys:
            return False
        probe_context = replace(
            context,
            requests={
                key: request_item
                for key, request_item in context.requests.items()
                if key not in window_keys
            },
        )
        checked.append({
            "type": "EXPLICIT_REQUEST_WINDOW",
            "start_date": window[0].isoformat(),
            "end_date": window[-1].isoformat(),
            "request_count": len(window_keys),
            "message": (
                f"{window[0].isoformat()}〜{window[-1].isoformat()}の"
                f"明示希望{len(window_keys)}件を診断上だけ外した場合の生成可否を確認"
            ),
        })
        feasible = _run_probe(
            probe_context, started=started, limit_seconds=limit_seconds, seconds=8,
        )
        if feasible:
            show_verified_scope(window_keys)
        return feasible

    verified_window: list[date] | None = None
    for window in windows:
        if probe_window(window):
            verified_window = window
            break

    # Narrow a verified calendar block further. If neither half works on its
    # own, the conflict genuinely spans both halves and the current block is
    # the smallest verified range found within the diagnosis budget.
    while verified_window and len(verified_window) > 1:
        midpoint = math.ceil(len(verified_window) / 2)
        halves = [verified_window[:midpoint], verified_window[midpoint:]]
        narrowed = next((half for half in halves if half and probe_window(half)), None)
        if narrowed is None:
            break
        verified_window = narrowed

    verified_keys: set[tuple[str, date]] | None = None
    if verified_window:
        window_dates = set(verified_window)
        verified_keys = {key for key in explicit_keys if key[1] in window_dates}
        # Greedily restore requests while the model remains feasible. This
        # produces a compact, verified set to review without changing the DB.
        for key in sorted(verified_keys, key=lambda item: (item[1], item[0])):
            if (
                len(verified_keys) <= 1
                or _remaining_seconds(started, limit_seconds) <= repair_reserve_seconds
            ):
                break
            trial_keys = verified_keys - {key}
            probe_context = replace(
                context,
                requests={
                    request_key: request_item
                    for request_key, request_item in context.requests.items()
                    if request_key not in trial_keys
                },
            )
            checked.append({
                "type": "EXPLICIT_REQUEST_REDUCTION",
                "request_count": len(trial_keys),
                "message": f"競合候補を{len(trial_keys)}件へ絞った場合の生成可否を確認",
            })
            if _run_probe(
                probe_context,
                started=started,
                limit_seconds=limit_seconds,
                seconds=6,
            ):
                verified_keys = trial_keys
                show_verified_scope(verified_keys)

    conflict_rows = explicit
    scope_message = "明示希望をすべて外すと生成可能になることを確認しました。"
    confidence = "HIGH"
    if verified_window:
        window_dates = set(verified_window)
        conflict_rows = [
            item
            for item in explicit
            if item[0][1] in window_dates
            and (verified_keys is None or item[0] in verified_keys)
        ]
        scope_message = (
            f"{verified_window[0].isoformat()}〜{verified_window[-1].isoformat()}の"
            f"表示した明示希望{len(conflict_rows)}件だけを外すと"
            "生成可能になることを確認しました。"
        )
    else:
        confidence = "MEDIUM"

    request_conflicts = [
        _request_conflict_item(context, key, request_item)
        for key, request_item in conflict_rows
    ]
    issue = {
        "code": "EXPLICIT_REQUEST_COMBINATION_CONFLICT",
        "severity": "ERROR",
        "confidence": confidence,
        "category": "強い候補",
        "title": "勤務希望と期間全体の制約が競合しています",
        "message": (
            f"{scope_message} 競合する制約の種類までは特定できていません。"
        ),
        "request_conflicts": request_conflicts,
        "suggestion": "表示した希望は確認候補です。変更が必要な件数は未確定です。希望は診断によって変更されていません。",
    }
    recommendation = {
        "code": "REVIEW_EXPLICIT_REQUEST_COMBINATION",
        "title": "表示された期間の勤務希望を見直す",
        "message": issue["suggestion"],
    }
    return [issue], [recommendation], checked, _remaining_seconds(started, limit_seconds) <= 1


def _verified_request_repairs(
    context: Any,
    *,
    started: float,
    limit_seconds: float,
    request_keys: set[tuple[str, date]] | None = None,
    max_options: int = 3,
) -> tuple[list[dict[str, Any]], dict[str, int], bool]:
    """Find request changes that are proven feasible without mutating the context."""
    requests = sorted(
        (
            (key, request_item)
            for key, request_item in context.requests.items()
            if _is_explicit_request(request_item)
            and (request_keys is None or key in request_keys)
            and key not in getattr(context, "fixed_assignments", {})
        ),
        key=lambda item: (item[0][1], item[0][0]),
    )
    shifts = context.shifts_by_id
    employees = {item.id: item for item in context.employees}
    candidates_by_request: list[
        tuple[tuple[str, date], list[str | None]]
    ] = []
    for key, request_item in requests:
        current_shift_id = (
            request_item.shift_type_id
            if request_item.request_type == RequestType.SHIFT
            else None
        )
        alternatives = [
            candidate
            for candidate in _ordered_candidate_shifts(
                context,
                key[0],
                key[1],
                current_shift_id,
            )
            if not (
                request_item.request_type == RequestType.SHIFT
                and candidate == request_item.shift_type_id
            )
        ]
        if request_item.request_type == RequestType.OFF:
            alternatives.insert(0, PAID_REQUEST)
        candidates_by_request.append((key, alternatives))

    # Check every conflicting request at the same priority before moving to less
    # similar shifts. This prevents one employee with many shifts from consuming
    # the whole diagnostic budget.
    candidate_changes: list[tuple[tuple[str, date], str | None]] = []
    max_alternatives = max(
        (len(alternatives) for _, alternatives in candidates_by_request),
        default=0,
    )
    for index in range(max_alternatives):
        for key, alternatives in candidates_by_request:
            if index < len(alternatives):
                candidate_changes.append((key, alternatives[index]))

    stats = {
        "requests_considered": len(requests),
        "alternatives_considered": len(candidate_changes),
        "single_probes": 0,
        "combination_probes": 0,
    }

    def test_changes(changes: list[tuple[tuple[str, date], str | None]]) -> bool:
        remaining = _remaining_seconds(started, limit_seconds)
        if remaining <= 1:
            return False
        control = active_search.get()
        if control:
            control.check()
            if frozenset(changes) in control.tested:
                return False
        trial, _ = changed_context(context, dict(changes))
        result = solve_context(
            trial,
            phase=5,
            time_limit_seconds=min(5.0, remaining),
            optimize=False,
        )
        return _is_feasible_status(result.status) and not validate_assignment_map(
            trial, result.assignments, result.extra_early
        )[0]

    def render_option(
        changes: list[tuple[tuple[str, date], str | None]],
    ) -> dict[str, Any]:
        rendered: list[dict[str, Any]] = []
        for key, candidate in changes:
            request_item = context.requests[key]
            rendered.append(
                {
                    "employee_id": key[0],
                    "employee_name": employees[key[0]].name,
                    "target_date": key[1].isoformat(),
                    "from": _request_label(context, request_item),
                    "to_shift_type_id": None if candidate == PAID_REQUEST else candidate,
                    "to_request_type": "PAID_LEAVE" if candidate == PAID_REQUEST else "SHIFT" if candidate else None,
                    "to": "有休" if candidate == PAID_REQUEST else shifts[candidate].symbol if candidate else "希望なし（曜日既定があれば既定に戻す）",
                }
            )
        count = len(rendered)
        _, adjustments = changed_context(context, dict(changes))
        paid_impact = " / ".join(
            f"{employees[item['employee_id']].name}の有休目標 {item['from_units']/2:g}→{item['to_units']/2:g}日"
            for item in adjustments
        )
        return {
            "verified": True,
            "scope": "ALL_CONSTRAINTS",
            "validation_errors": [],
            "paid_leave_adjustments": adjustments,
            "changes": rendered,
            "reason": "表示した変更を一時適用した診断用生成で、全制約を満たすことを確認しました。",
            "resolved_issue_codes": ["EXPLICIT_REQUEST_COMBINATION_CONFLICT"],
            "impact": f"勤務希望{count}件を変更します。保存データは診断では変更していません。" + paid_impact,
            "message": f"この{count}件を変更すると生成可能です。",
        }

    options: list[dict[str, Any]] = []
    for change in candidate_changes:
        if len(options) >= max_options or _remaining_seconds(started, limit_seconds) <= 1:
            break
        stats["single_probes"] += 1
        if test_changes([change]):
            options.append(render_option([change]))
            publish_repair(options[-1])

    # Pair probes are deliberately limited to the compact conflict set. Continue
    # until a verified option is found or the shared diagnostic budget expires.
    if len(options) < max_options:
        for left, right in itertools.combinations(candidate_changes, 2):
            if len(options) >= max_options or _remaining_seconds(started, limit_seconds) <= 1:
                break
            if left[0] == right[0]:
                continue
            stats["combination_probes"] += 1
            if test_changes([left, right]):
                options.append(render_option([left, right]))
                publish_repair(options[-1])

    timed_out = bool(candidate_changes) and len(options) < max_options and _remaining_seconds(started, limit_seconds) <= 1
    return options, stats, timed_out


def _part_replacement_diagnostic(
    context: Any,
    *,
    started: float,
    limit_seconds: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], bool]:
    sources = [
        source for source in part_replacement_sources(context)
        if context.staffing_exceptions.get((
            source.target_date,
            context.shifts_by_id[source.replacement_shift_type_id].credited_shift_id()
            or source.replacement_shift_type_id,
        ), 1) is not None
    ]
    if not sources:
        return [], [], [], False

    by_employee: dict[str, list[Any]] = {}
    for source in sources:
        by_employee.setdefault(source.employee_id, []).append(source)

    checked: list[dict[str, Any]] = []
    employees = {employee.id: employee for employee in context.employees}
    ordered = sorted(
        by_employee.items(),
        key=lambda item: (-len(item[1]), employees[item[0]].name, item[0]),
    )
    for employee_id, employee_sources in ordered:
        details = []
        for source in sorted(employee_sources, key=lambda item: item.target_date):
            request_item = context.requests.get((employee_id, source.target_date))
            details.append(
                {
                    "target_date": source.target_date.isoformat(),
                    "default_shift_symbol": _safe_symbol(
                        context, source.expected_shift_type_id
                    ),
                    "replacement_shift_symbol": _safe_symbol(
                        context, source.replacement_shift_type_id
                    ),
                    "request_label": (
                        _request_label(context, request_item)
                        if request_item is not None
                        else "別勤務"
                    ),
                }
            )

        employee = employees[employee_id]
        checked.append(
            {
                "type": "PART_REPLACEMENT",
                "employee_id": employee_id,
                "employee_name": employee.name,
                "replacement_count": len(details),
                "replacement_dates": details,
                "message": (
                    f"{employee.name}: ③/④の既定勤務が不在になる日が"
                    f"{len(details)}日あり、遅F補充が派生します。"
                ),
            }
        )

        if _remaining_seconds(started, limit_seconds) <= 2:
            return [], [], checked, True

        exclusions = {
            (source.employee_id, source.target_date) for source in employee_sources
        }
        probe_context = replace(
            context,
            part_replacement_exclusions={
                *context.part_replacement_exclusions,
                *exclusions,
            },
        )
        if not _run_probe(
            probe_context,
            started=started,
            limit_seconds=limit_seconds,
            seconds=8,
        ):
            continue

        date_labels = "、".join(item["target_date"] for item in details)
        issue = {
            "code": "PART_REPLACEMENT_CONFLICT_VERIFIED",
            "severity": "ERROR",
            "confidence": "HIGH",
            "category": "確定原因",
            "employee_id": employee_id,
            "employee_name": employee.name,
            "replacement_count": len(details),
            "replacement_dates": details,
            "title": "③/④不在日の遅F補充と勤務希望が競合しています",
            "message": (
                f"{employee.name}は曜日既定の③/④を希望で上書きしている日が"
                f"{len(details)}日あり、その日ごとに遅F補充が必要です。"
                "この職員由来の遅F補充を診断上だけ外すと生成可能になることを確認しました。"
            ),
            "suggestion": (
                f"対象日（{date_labels}）の希望または曜日既定を見直すか、"
                "遅Fを配置できる正社員の希望・禁止設定を確認してください。"
            ),
        }
        recommendation = {
            "code": "REVIEW_PART_REPLACEMENT",
            "title": f"{employee.name}の③/④既定日と希望を確認する",
            "message": issue["suggestion"],
        }
        return [issue], [recommendation], checked, False

    return [], [], checked, _remaining_seconds(started, limit_seconds) <= 1


def _staffing_group_summary(
    context: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    diagnostic_issues: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []
    checked_constraints: list[dict[str, Any]] = []

    if not any(group.min_count > 0 for group in context.staffing_groups):
        return [], [], []
    saturated = saturated_staffing(context)
    for group in context.staffing_groups:
        if group.min_count <= 0:
            continue
        candidate_count = 0
        fixed_count = 0
        reason_counts: Counter[str] = Counter()
        member_symbols = [_safe_symbol(context, shift_id) for shift_id in group.member_shift_type_ids]

        for employee in context.employees:
            if employee.excluded_from_staffing_count:
                reason_counts["必須人数にカウントしない職員"] += 1
                continue
            if not employee.is_available(group.target_date):
                reason_counts["勤務対象外または在籍期間外"] += 1
                continue

            request_item = context.requests.get((employee.id, group.target_date))
            fixed_shift_id = context.fixed_assignments.get((employee.id, group.target_date))
            explicit_shift_id = fixed_shift_id
            if not explicit_shift_id and request_item and request_item.request_type == RequestType.SHIFT:
                explicit_shift_id = request_item.shift_type_id

            if explicit_shift_id and explicit_shift_id in group.member_shift_type_ids:
                fixed_count += 1

            if fixed_shift_id and fixed_shift_id not in group.member_shift_type_ids:
                reason_counts["別勤務で固定済み"] += 1
                continue
            if request_item and request_item.request_type not in {RequestType.SHIFT, RequestType.GENERIC_NIGHT}:
                reason_counts[f"{_request_label(context, request_item)}希望あり"] += 1
                continue
            if (
                request_item
                and request_item.request_type == RequestType.SHIFT
                and request_item.shift_type_id not in group.member_shift_type_ids
            ):
                reason_counts["別勤務希望あり"] += 1
                continue

            if any(
                staffing_candidate(context, employee, group.target_date, context.shifts_by_id[sid], saturated)
                for sid in group.member_shift_type_ids if sid in context.shifts_by_id
            ):
                candidate_count += 1
            else:
                reason_counts["勤務条件・資格・必要人数上限"] += 1

        excluded_reasons = [
            {"reason": reason, "count": count}
            for reason, count in reason_counts.most_common()
        ]
        checked_constraints.append(
            {
                "type": "STAFFING_GROUP",
                "rule_id": group.rule_id,
                "group_name": group.name,
                "target_date": group.target_date.isoformat(),
                "required_count": group.min_count,
                "fixed_count": fixed_count,
                "candidate_count": candidate_count,
                "member_shifts": member_symbols,
                "excluded_reasons": excluded_reasons,
                "message": (
                    f"{group.target_date.isoformat()} {group.name}: "
                    f"{group.min_count}名以上 / 固定済み{fixed_count}名 / 候補{candidate_count}名"
                ),
            }
        )
        if candidate_count < group.min_count:
            diagnostic_issues.append(
                {
                    "code": "STAFFING_GROUP_CANDIDATE_SHORTAGE",
                    "severity": "ERROR",
                    "confidence": "HIGH",
                    "category": "確定原因",
                    "rule_id": group.rule_id,
                    "group_name": group.name,
                    "target_date": group.target_date.isoformat(),
                    "required_count": group.min_count,
                    "fixed_count": fixed_count,
                    "candidate_count": candidate_count,
                    "member_shifts": member_symbols,
                    "excluded_reasons": excluded_reasons,
                    "title": "勤務グループ人数の候補が不足しています",
                    "message": (
                        f"{group.target_date.isoformat()}の勤務グループ「{group.name}」は"
                        f"{group.min_count}名以上必要ですが、配置候補が{candidate_count}名です。"
                    ),
                }
            )
            recommendations.append(
                {
                    "code": "RELAX_STAFFING_GROUP",
                    "rule_id": group.rule_id,
                    "title": f"{group.name}の下限人数を見直す",
                    "message": (
                        f"{group.target_date.isoformat()}は下限{group.min_count}名に対して"
                        f"候補{candidate_count}名です。下限を下げる、対象勤務を追加する、"
                        "または職員の禁止設定・希望休を見直してください。"
                    ),
                }
            )

            publish_finding(diagnostic_issues[-1], recommendations[-1])
    return diagnostic_issues, recommendations, checked_constraints


def _group_relaxation_diagnostic(
    context: Any,
    *,
    started: float,
    limit_seconds: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, list[dict[str, Any]]]:
    if not any(group.min_count > 0 for group in context.staffing_groups) or _remaining_seconds(started, limit_seconds) <= 3:
        return [], [], False, []

    no_group_context = replace(
        context, staffing_groups=[replace(group, min_count=0) for group in context.staffing_groups]
    )
    if _run_probe(no_group_context, started=started, limit_seconds=limit_seconds, seconds=10):
        publish(finding="勤務グループの最低人数を診断上だけ外すと生成できました。",
                stage="日別の勤務グループ人数を確認中")
        relaxation_candidates, candidate_timed_out = _single_group_relaxation_candidates(
            context,
            started=started,
            limit_seconds=limit_seconds,
        )
        if relaxation_candidates:
            issue = {
                "code": "STAFFING_GROUP_SINGLE_RELAXATION_VERIFIED",
                "severity": "ERROR",
                "confidence": "HIGH",
                "category": "強い候補",
                "title": "勤務グループ人数を1日だけ下げると生成できる可能性があります",
                "message": relaxation_candidates[0]["message"],
            }
            return [issue], [
                {
                    "code": "LOWER_ONE_STAFFING_GROUP_MINIMUM",
                    "title": "候補の勤務グループ人数を一時緩和する",
                    "message": "候補を選択して再生成すると、勤務グループ設定を変更せず一時緩和で生成できます。",
                }
            ], candidate_timed_out, relaxation_candidates
        return [
            {
                "code": "STAFFING_GROUP_CONFLICT",
                "severity": "ERROR",
                "confidence": "HIGH",
                "category": "強い候補",
                "title": "勤務グループ人数が現在条件と競合しています",
                "message": (
                    "勤務グループ人数を外すと生成可能なため、勤務グループ人数の下限または対象勤務が"
                    "現在の希望・禁止設定・連勤制約と競合している可能性が高いです。"
                ),
            }
        ], [
            {
                "code": "REVIEW_STAFFING_GROUPS",
                "title": "勤務グループ人数を見直す",
                "message": (
                    "下限を1名下げる、対象勤務に実運用上カウントしてよい勤務を追加する、"
                    "または該当日の希望休・禁止設定を見直してください。"
                ),
            }
        ], False, []

    if _remaining_seconds(started, limit_seconds) <= 3:
        return [], [], True, []

    relaxed_groups = [
        replace(group, min_count=max(0, group.min_count - 1))
        for group in context.staffing_groups
    ]
    relaxed_context = replace(context, staffing_groups=relaxed_groups)
    if _run_probe(relaxed_context, started=started, limit_seconds=limit_seconds, seconds=12):
        return [
            {
                "code": "STAFFING_GROUP_LOWER_BOUND_TIGHT",
                "severity": "ERROR",
                "confidence": "HIGH",
                "category": "強い候補",
                "title": "勤務グループ人数の下限が厳しすぎます",
                "message": (
                    "勤務グループ人数を各1名下げると生成可能なため、現在の下限人数が"
                    "他の制約と同時に満たせていません。"
                ),
            }
        ], [
            {
                "code": "LOWER_STAFFING_GROUP_MINIMUMS",
                "title": "勤務グループ下限を1名下げる",
                "message": "まず勤務グループ人数の下限を1名下げて再生成してください。",
            }
        ], False, []

    return [], [], _remaining_seconds(started, limit_seconds) <= 1, []


def _single_group_relaxation_candidates(
    context: Any,
    *,
    started: float,
    limit_seconds: float,
) -> tuple[list[dict[str, Any]], bool]:
    candidates: list[dict[str, Any]] = []
    candidate_groups = [group for group in context.staffing_groups if group.min_count > 0]
    candidate_groups.sort(key=lambda group: (-group.min_count, group.target_date, group.name, group.rule_id))
    for group in candidate_groups:
        if len(candidates) >= 3 or _remaining_seconds(started, limit_seconds) <= 1:
            break
        proposed_min = max(0, group.min_count - 1)
        relaxed_groups = [
            replace(item, min_count=proposed_min)
            if item.rule_id == group.rule_id and item.target_date == group.target_date
            else item
            for item in context.staffing_groups
        ]
        relaxed_context = replace(context, staffing_groups=relaxed_groups)
        if not _run_probe(relaxed_context, started=started, limit_seconds=limit_seconds, seconds=4):
            continue
        member_symbols = [
            _safe_symbol(context, shift_id) for shift_id in group.member_shift_type_ids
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
                    f"{group.min_count}→{proposed_min}に下げると生成できる可能性があります。"
                ),
            }
        )
        publish(relaxation_candidates=candidates.copy())
    return candidates, _remaining_seconds(started, limit_seconds) <= 1


def _precheck_diagnostic_issues(precheck_issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "code": str(issue.get("code", "PRECHECK_ISSUE")),
            "severity": str(issue.get("severity", "ERROR")),
            "confidence": "HIGH",
            "category": "確定原因",
            "title": "事前検証で生成不能原因を検出しました",
            "message": _precheck_message(issue),
            "suggestion": _precheck_suggestion(issue),
        }
        for issue in precheck_issues
    ]


def _precheck_message(issue: dict[str, Any]) -> str:
    code = issue.get("code")
    employee_name = str(issue.get("employee_name", "対象職員"))
    if code == "FIXED_HOLIDAY_EXCEEDS_TARGET":
        return (
            f"{employee_name}の固定公休が{issue.get('required_days')}日あり、"
            f"職員別公休{issue.get('current_days')}日を超えています。"
        )
    if code == "HALF_HOLIDAY_LIMIT_EXCEEDED":
        return (
            f"{employee_name}の早/休・休/早が{issue.get('current_count')}件あります。"
            f"上限は{issue.get('max_count')}件です。"
        )
    if code == "HALF_HOLIDAY_PARITY_MISMATCH":
        return (
            f"{employee_name}の半日公休希望と公休目標の0.5日単位が一致しません。"
            "早/休または休/早の希望数を見直してください。"
        )
    if code == "HALF_HOLIDAY_AUTO_DISABLED":
        return (
            f"{employee_name}は半日出勤の自動生成が許可されていないため、"
            "公休0.5日分の不整合を自動補正できません。"
        )
    if code == "MAX_CONSECUTIVE_REQUEST_EXCEEDS_LIMIT":
        return (
            f"{employee_name}の希望勤務が{issue.get('start_date')}〜{issue.get('end_date')}で"
            f"{issue.get('consecutive_days')}連勤になり、最大{issue.get('max_consecutive_days')}日を超えています。"
        )
    if code == "START_POST_NIGHT_PREVIOUS_FINAL_CONFLICT":
        return (
            f"{employee_name}の{issue.get('target_date')}の明け希望は、前月確定版の前日夜勤と一致しません。"
        )
    if code == "NIGHT_MAX_TOTAL_SHORTAGE":
        return issue.get("message") or (
            f"必要な夜勤数{issue.get('required_count')}回に対して、夜勤最大回数の合計が"
            f"{issue.get('max_count')}回しかありません。"
        )
    return str(issue.get("message") or f"{code or '事前検証'}で生成不能原因を検出しました。")


def _precheck_suggestion(issue: dict[str, Any]) -> str:
    code = issue.get("code")
    if code == "FIXED_HOLIDAY_EXCEEDS_TARGET":
        return f"職員別公休を{issue.get('required_days')}日以上にしてください。"
    if code == "HALF_HOLIDAY_LIMIT_EXCEEDED":
        return "早/休・休/早の希望を上限以内に減らしてください。"
    if code == "HALF_HOLIDAY_PARITY_MISMATCH":
        return "同じ職員に半日公休をもう1件追加するか、既存の半日公休希望を変更してください。"
    if code == "HALF_HOLIDAY_AUTO_DISABLED":
        return "職員詳細で半日出勤の自動生成を許可するか、早/休または休/早の希望を明示してください。"
    if code == "MAX_CONSECUTIVE_REQUEST_EXCEEDS_LIMIT":
        return "希望勤務を変更し、最大連勤日数以内にしてください。"
    if code == "START_POST_NIGHT_PREVIOUS_FINAL_CONFLICT":
        return "前月確定版または対象期間初日の明け希望を確認してください。"
    if code == "NIGHT_MAX_TOTAL_SHORTAGE":
        return issue.get("suggestion") or "夜勤可能職員の配置を確認してください。"
    return str(issue.get("suggestion") or "該当設定を確認してください。")


def _precheck_recommendations(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "code": str(issue.get("code", "PRECHECK_ISSUE")),
            "title": "事前検証エラーを修正する",
            "message": _precheck_suggestion(issue),
        }
        for issue in issues
    ]


def _night_limit_check(context: Any, started: float, limit_seconds: float) -> dict[str, Any] | None:
    """Try higher limits on detached copies and validate only the increases actually used."""
    eligible = [e for e in context.employees if e.can_work_night and e.night_max < len(context.dates)]
    if not eligible:
        return None
    shifts = context.shifts_by_id
    night_ids = {sid for sid, shift in shifts.items() if shift.category == ShiftCategory.NIGHT}
    requested = Counter(
        employee_id for (employee_id, _), item in context.requests.items()
        if item.request_type == RequestType.GENERIC_NIGHT or item.shift_type_id in night_ids
    )
    if not requested and not any(
        count and sid in night_ids for (_, sid), (count, _) in staffing_count_bounds(context).items()
    ) and not any(g.min_count and night_ids.intersection(g.member_shift_type_ids) for g in context.staffing_groups):
        return None

    last_proof = ""

    def report(status: str, message: str, changes=None):
        return {"type": "NIGHT_LIMIT_CHECK", "status": status, "message": last_proof + message,
                "changes": changes or []}

    original = {e.id: e.night_max for e in eligible}
    trial = replace(context, employees=deepcopy(context.employees))
    ceiling = len(context.dates)
    # Reserve time for the existing request and staffing diagnostics.
    budget = min(36.0, _remaining_seconds(started, limit_seconds) * 0.4)
    deadline = time.monotonic() + budget
    for index, increment in enumerate((1, 2, ceiling)):
        remaining = deadline - time.monotonic()
        if remaining < 0.5:
            break
        for employee in trial.employees:
            if employee.id in original:
                employee.night_max = min(ceiling, original[employee.id] + increment)
        label = f"各職員＋{increment}回まで" if increment < ceiling else "上限なし"
        publish(stage=f"夜勤上限を試算中（{label}）")
        result = solve_context(
            trial, phase=5, optimize=False,
            diagnostic_night_limits=original if increment < ceiling else None,
            time_limit_seconds=remaining / (3 - index),
        )
        if result.status == SolverStatus.INFEASIBLE:
            if increment == ceiling:
                return report("INFEASIBLE", "夜勤上限を外しても生成できません。ほかの条件も確認してください。")
            last_proof = f"夜勤上限を各職員＋{increment}回まで増やしても生成できません。"
            publish(finding=last_proof)
        if not _is_feasible_status(result.status):
            continue
        counts = Counter(eid for (eid, _), sid in result.assignments.items() if sid in night_ids)
        changes = []
        for employee in trial.employees:
            eid = employee.id
            if eid not in original:
                continue
            employee.night_max = original[eid]
            if counts[eid] > max(original[eid], requested[eid]):
                employee.night_max = counts[eid]
                changes.append({"employee_id": eid, "employee_name": employee.name,
                                "before": original[eid], "after": counts[eid]})
        if validate_assignment_map(trial, result.assignments, result.extra_early)[0]:
            continue
        if not changes:
            return report("UNCHANGED", "夜勤上限を変更せずに生成可能な勤務表を確認しました。")
        total = sum(row["after"] - row["before"] for row in changes)
        return report("VERIFIED", (
            f"以下の{len(changes)}名の夜勤上限を合計{total}回増やすと、診断時の勤務希望を維持して"
            "生成できることを確認しました。設定は変更していません。"
        ), changes)
    return report("UNCONFIRMED", "診断時間内に夜勤上限の変更だけで生成できるか確認できませんでした。")


def diagnose_infeasible(period_id: str, *, time_limit_seconds: int = 300, snapshot=None) -> dict[str, Any]:
    session = get_session()
    if snapshot is None:
        ensure_period_employee_settings(session, period_id)
    try:
        context = snapshot or load_context(session, period_id)
    except SchedulingInputError as error:
        return {
            "status": SolverStatus.ERROR.value,
            "errors": error.messages,
            "suggestions": [],
            "repair_options": [],
            "diagnostic_stats": {},
            "precheck_issues": [],
            "warnings": [],
            "diagnostic_issues": [
                {
                    "code": "INPUT_ERROR",
                    "severity": "ERROR",
                    "confidence": "HIGH",
                    "category": "確定原因",
                    "title": "入力データに不整合があります",
                    "message": message,
                }
                for message in error.messages
            ],
            "recommendations": [],
            "relaxation_candidates": [],
            "checked_constraints": [],
            "timed_out": False,
        }

    started = time.monotonic()
    limit_seconds = min(
        max(1.0, float(time_limit_seconds)),
        DIAGNOSTIC_TIME_LIMIT_SECONDS,
    )
    publish(stage="事前検証中")
    precheck = precheck_context(context)
    initial_issues = _precheck_diagnostic_issues(precheck["issues"])
    publish(stage="勤務グループと日別の必要人数を確認中",
            diagnostic_issues=initial_issues, warnings=precheck["warnings"],
            recommendations=_precheck_recommendations(precheck["issues"]))
    structural_issues, structural_recommendations, checked_constraints = _staffing_group_summary(
        context
    )
    simultaneous_issues, simultaneous_recommendations, simultaneous_checked = simultaneous_staffing_summary(context)
    structural_issues = [*simultaneous_issues, *structural_issues]
    structural_recommendations = [*simultaneous_recommendations, *structural_recommendations]
    checked_constraints = [*simultaneous_checked, *checked_constraints]

    publish(stage="現在の条件で生成可否を確認中",
            checked_constraints=checked_constraints.copy())
    if not precheck["issues"] and not simultaneous_issues:
        baseline_result = solve_context(
            context,
            phase=5,
            time_limit_seconds=min(8.0, max(1.0, _remaining_seconds(started, limit_seconds))),
            optimize=False,
        )
        if _is_feasible_status(baseline_result.status) and not validate_assignment_map(
            context, baseline_result.assignments, baseline_result.extra_early
        )[0]:
            return {
                "status": "FEASIBLE",
                "suggestions": [],
                "repair_options": [],
                "diagnostic_stats": {},
                "precheck_issues": [],
                "warnings": precheck["warnings"],
                "constraint_issues": precheck["constraint_issues"],
                "ban_overrides": precheck["ban_overrides"],
                "diagnostic_issues": [],
                "recommendations": [
                    {
                        "code": "RETRY_GENERATION",
                        "title": "自動生成を再実行する",
                        "message": "現在の条件では実行可能解を確認できました。自動生成を再実行してください。",
                    }
                ],
                "relaxation_candidates": [],
                "checked_constraints": checked_constraints,
                "timed_out": False,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "message": "現在の条件では生成可能です。自動生成を再実行してください。",
            }

    night_check = _night_limit_check(context, started, limit_seconds)
    if night_check:
        checked_constraints.append(night_check)
        publish(checked_constraints=checked_constraints.copy(), finding="")

    if precheck["issues"] or simultaneous_issues:
        publish(stage="修正案を検証中")
        legacy_suggestions = suggestions_from_precheck(precheck["issues"])
        recommendations = _precheck_recommendations(precheck["issues"])
        repairs, stats, timed_out = _verified_request_repairs(
            context, started=started, limit_seconds=limit_seconds,
        )
        return {
            "status": "DIAGNOSED",
            "suggestions": legacy_suggestions,
            "repair_options": repairs,
            "diagnostic_stats": stats,
            "precheck_issues": precheck["issues"],
            "warnings": precheck["warnings"],
            "constraint_issues": precheck["constraint_issues"],
            "ban_overrides": precheck["ban_overrides"],
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "diagnostic_issues": [
                *_precheck_diagnostic_issues(precheck["issues"]),
                *structural_issues,
            ],
            "recommendations": [*recommendations, *structural_recommendations],
            "relaxation_candidates": [],
            "checked_constraints": checked_constraints,
            "timed_out": timed_out,
            "message": "複数勤務の同時充足不足を検出しました。" if simultaneous_issues else "事前検証で生成不能の原因候補を検出しました。",
        }

    publish(stage="勤務希望の競合を確認中")
    (
        request_issues,
        request_recommendations,
        request_checked,
        request_timed_out,
    ) = _explicit_request_conflict_diagnostic(
        context,
        started=started,
        limit_seconds=min(limit_seconds, 90.0),
    )
    checked_constraints.extend(request_checked)
    if request_issues:
        publish(stage="勤務希望の修正案を検証中", finding="",
                diagnostic_issues=[*structural_issues, *request_issues],
                recommendations=[*structural_recommendations, *request_recommendations],
                checked_constraints=checked_constraints.copy())
        paid_repairs, paid_stats, _ = probe_repairs(
            context, started=started, limit=min(limit_seconds, 180.0),
        )
        conflict_keys = {
            (str(item["employee_id"]), date.fromisoformat(str(item["target_date"])))
            for issue in request_issues
            for item in issue.get("request_conflicts", [])
        }
        repair_options, diagnostic_stats, repair_timed_out = _verified_request_repairs(
            context,
            started=started,
            limit_seconds=limit_seconds,
            request_keys=conflict_keys,
            max_options=max(0, 3-len(paid_repairs)),
        )
        repair_options = (paid_repairs + repair_options)[:3]
        for key, value in paid_stats.items():
            diagnostic_stats[key] = diagnostic_stats.get(key, 0) + value
        checked_constraints.append(
            {
                "type": "REQUEST_REPAIR_SEARCH",
                **diagnostic_stats,
                "message": (
                    f"競合希望{diagnostic_stats['requests_considered']}件について、"
                    f"単独変更{diagnostic_stats['single_probes']}通り、"
                    f"2件組み合わせ{diagnostic_stats['combination_probes']}通りを確認"
                ),
            }
        )
        return {
            "status": "DIAGNOSED",
            "suggestions": repair_options,
            "repair_options": repair_options,
            "diagnostic_stats": diagnostic_stats,
            "precheck_issues": precheck["issues"],
            "warnings": precheck["warnings"],
            "constraint_issues": precheck["constraint_issues"],
            "ban_overrides": precheck["ban_overrides"],
            "diagnostic_issues": [*structural_issues, *request_issues],
            "recommendations": [
                *structural_recommendations,
                *request_recommendations,
            ],
            "relaxation_candidates": [],
            "checked_constraints": checked_constraints,
            "timed_out": request_timed_out or repair_timed_out,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "message": (
                "競合する明示希望と、生成可能であることを確認した修正案を検出しました。"
                if repair_options
                else "競合する明示希望を検出しましたが、時間内に生成可能な修正案を確認できませんでした。"
            ),
        }

    publish(stage="遅F補充を確認中", checked_constraints=checked_constraints.copy())
    (
        replacement_issues,
        replacement_recommendations,
        replacement_checked,
        replacement_timed_out,
    ) = _part_replacement_diagnostic(
        context,
        started=started,
        limit_seconds=limit_seconds,
    )
    checked_constraints.extend(replacement_checked)
    if replacement_issues:
        return {
            "status": "DIAGNOSED",
            "suggestions": [],
            "repair_options": [],
            "diagnostic_stats": {},
            "precheck_issues": precheck["issues"],
            "warnings": precheck["warnings"],
            "constraint_issues": precheck["constraint_issues"],
            "ban_overrides": precheck["ban_overrides"],
            "diagnostic_issues": [*structural_issues, *replacement_issues],
            "recommendations": [
                *structural_recommendations,
                *replacement_recommendations,
            ],
            "relaxation_candidates": [],
            "checked_constraints": checked_constraints,
            "timed_out": replacement_timed_out,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "message": "③/④不在日の遅F補充に関する生成不能原因を検出しました。",
        }

    publish(stage="勤務グループ人数を試算中", checked_constraints=checked_constraints.copy())
    (
        relaxation_issues,
        relaxation_recommendations,
        probe_timed_out,
        relaxation_candidates,
    ) = (
        _group_relaxation_diagnostic(
            context,
            started=started,
            limit_seconds=limit_seconds,
        )
    )
    diagnostic_issues = [*structural_issues, *relaxation_issues]
    recommendations = [*structural_recommendations, *relaxation_recommendations]
    if diagnostic_issues:
        return {
            "status": "DIAGNOSED",
            "suggestions": [],
            "repair_options": [],
            "diagnostic_stats": {},
            "precheck_issues": precheck["issues"],
            "warnings": precheck["warnings"],
            "constraint_issues": precheck["constraint_issues"],
            "ban_overrides": precheck["ban_overrides"],
            "diagnostic_issues": diagnostic_issues,
            "recommendations": recommendations,
            "relaxation_candidates": relaxation_candidates,
            "checked_constraints": checked_constraints,
            "timed_out": probe_timed_out,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "message": "構造診断で生成不能の原因候補を検出しました。",
        }

    publish(stage="勤務希望の修正案を検証中")
    repair_options, diagnostic_stats, timed_out = _verified_request_repairs(
        context,
        started=started,
        limit_seconds=limit_seconds,
    )
    checked_constraints.append(
        {
            "type": "REQUEST_REPAIR_SEARCH",
            **diagnostic_stats,
            "message": (
                f"明示希望{diagnostic_stats['requests_considered']}件について、"
                f"単独変更{diagnostic_stats['single_probes']}通り、"
                f"2件組み合わせ{diagnostic_stats['combination_probes']}通りを確認"
            ),
        }
    )
    return {
        "status": "DIAGNOSED",
        "suggestions": repair_options,
        "repair_options": repair_options,
        "diagnostic_stats": diagnostic_stats,
        "precheck_issues": precheck["issues"],
        "warnings": precheck["warnings"],
        "constraint_issues": precheck["constraint_issues"],
        "ban_overrides": precheck["ban_overrides"],
        "diagnostic_issues": [],
        "recommendations": recommendations,
        "relaxation_candidates": relaxation_candidates,
        "checked_constraints": checked_constraints,
        "timed_out": timed_out,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "message": (
            "検証済みの希望変更候補を表示しています。"
            if repair_options
            else "時間内に検証済みの希望変更候補を発見できませんでした。勤務グループ・希望・禁止設定を確認してください。"
        ),
    }
