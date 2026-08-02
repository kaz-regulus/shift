from __future__ import annotations

import itertools
import time
from collections import Counter
from dataclasses import replace
from datetime import date
from typing import Any

from shift_planner.db import get_session
from shift_planner.domain import RequestType, SolverStatus
from shift_planner.services.period_settings import ensure_period_employee_settings
from shift_planner.services.precheck import precheck_context, suggestions_from_precheck
from shift_planner.services.request_day_shifts import (
    is_full_time_request_day_allowed_by_default,
)
from shift_planner.services.restrictions import is_explicit_shift_request, is_shift_allowed
from shift_planner.services.scheduling_context import SchedulingInputError, load_context
from shift_planner.services.solver import solve_with_relief_stages


DIAGNOSTIC_TIME_LIMIT_SECONDS = 30.0
REQUEST_REQUIRED_CODES = {
    "EARLY_REST",
    "REST_EARLY",
    "PAID_EARLY",
    "SHIFT_EARLY_REST",
    "SHIFT_REST_EARLY",
}


def _candidate_shifts(context: Any, employee_id: str, target_date: date) -> list[str | None]:
    candidates: list[str | None] = [None]
    employee = next((item for item in context.employees if item.id == employee_id), None)
    if not employee:
        return candidates
    for shift in context.shifts:
        if is_shift_allowed(context, employee, target_date, shift, request_mode=True):
            candidates.append(shift.id)
    return candidates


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
    result = solve_with_relief_stages(context, time_limit_seconds=min(seconds, remaining))
    return _is_feasible_status(result.status)


def _staffing_group_summary(
    context: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    diagnostic_issues: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []
    checked_constraints: list[dict[str, Any]] = []

    for group in context.staffing_groups:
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
            if request_item and request_item.request_type != RequestType.SHIFT:
                reason_counts[f"{_request_label(context, request_item)}希望あり"] += 1
                continue
            if (
                request_item
                and request_item.request_type == RequestType.SHIFT
                and request_item.shift_type_id not in group.member_shift_type_ids
            ):
                reason_counts["別勤務希望あり"] += 1
                continue

            can_work_group = False
            request_only_skipped = False
            for shift_id in group.member_shift_type_ids:
                shift = context.shifts_by_id.get(shift_id)
                if not shift:
                    continue
                explicit_shift = explicit_shift_id == shift.id
                explicit_request = is_explicit_shift_request(request_item, shift.id)
                if (
                    (shift.request_only or shift.code in REQUEST_REQUIRED_CODES)
                    and not explicit_shift
                    and not is_full_time_request_day_allowed_by_default(
                        context, employee, shift
                    )
                ):
                    request_only_skipped = True
                    continue
                if is_shift_allowed(
                    context,
                    employee,
                    group.target_date,
                    shift,
                    phase=5,
                    request_mode=explicit_shift,
                    ignore_employee_bans=explicit_request,
                ):
                    can_work_group = True
                    break

            if can_work_group:
                candidate_count += 1
            elif request_only_skipped:
                reason_counts["希望時のみ勤務は明示希望なし"] += 1
            else:
                reason_counts["勤務禁止・所属外・資格条件"] += 1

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

    return diagnostic_issues, recommendations, checked_constraints


def _group_relaxation_diagnostic(
    context: Any,
    *,
    started: float,
    limit_seconds: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, list[dict[str, Any]]]:
    if not context.staffing_groups or _remaining_seconds(started, limit_seconds) <= 3:
        return [], [], False, []

    no_group_context = replace(context, staffing_groups=[])
    if _run_probe(no_group_context, started=started, limit_seconds=limit_seconds, seconds=10):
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
        return (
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
        return "夜勤可能職員の最大回数を増やすか、必要夜勤数を見直してください。"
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


def diagnose_infeasible(period_id: str, *, time_limit_seconds: int = 300) -> dict[str, Any]:
    session = get_session()
    ensure_period_employee_settings(session, period_id)
    try:
        context = load_context(session, period_id)
    except SchedulingInputError as error:
        return {
            "status": SolverStatus.ERROR.value,
            "errors": error.messages,
            "suggestions": [],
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
    limit_seconds = min(float(time_limit_seconds), DIAGNOSTIC_TIME_LIMIT_SECONDS)
    precheck = precheck_context(context)
    structural_issues, structural_recommendations, checked_constraints = _staffing_group_summary(
        context
    )

    if precheck["issues"]:
        legacy_suggestions = suggestions_from_precheck(precheck["issues"])
        recommendations = _precheck_recommendations(precheck["issues"])
        return {
            "status": "DIAGNOSED",
            "suggestions": legacy_suggestions,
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
            "timed_out": False,
            "message": "事前検証で生成不能の原因候補を検出しました。",
        }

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

    suggestions: list[dict[str, Any]] = []
    requests = sorted(
        context.requests.items(),
        key=lambda item: (item[0][1], item[0][0]),
    )
    shifts = context.shifts_by_id
    employees = {item.id: item for item in context.employees}

    candidate_changes: list[tuple[tuple[str, date], str | None]] = []
    for key, request_item in requests:
        for candidate in _candidate_shifts(context, *key):
            if request_item.request_type == RequestType.SHIFT and candidate == request_item.shift_type_id:
                continue
            candidate_changes.append((key, candidate))

    def test_changes(changes: list[tuple[tuple[str, date], str | None]]) -> bool:
        remaining = _remaining_seconds(started, limit_seconds)
        if remaining <= 0:
            return False
        result = solve_with_relief_stages(
            context,
            time_limit_seconds=min(5.0, remaining),
            request_overrides=dict(changes),
        )
        return _is_feasible_status(result.status)

    for key, candidate in candidate_changes:
        if len(suggestions) >= 3 or _remaining_seconds(started, limit_seconds) <= 0:
            break
        if not test_changes([(key, candidate)]):
            continue
        request_item = context.requests[key]
        current = (
            shifts[request_item.shift_type_id].symbol
            if request_item.shift_type_id
            else request_item.request_type.value
        )
        suggestions.append(
            {
                "verified": True,
                "changes": [
                    {
                        "employee_id": key[0],
                        "employee_name": employees[key[0]].name,
                        "target_date": key[1].isoformat(),
                        "from": current,
                        "to_shift_type_id": candidate,
                        "to": shifts[candidate].symbol if candidate else "希望なし",
                    }
                ],
                "message": "この1セルを変更すると生成できる可能性があります。",
            }
        )

    if len(suggestions) < 3:
        limited = candidate_changes[:12]
        for left, right in itertools.combinations(limited, 2):
            if len(suggestions) >= 3 or _remaining_seconds(started, limit_seconds) <= 0:
                break
            if left[0] == right[0]:
                continue
            changes = [left, right]
            if not test_changes(changes):
                continue
            rendered: list[dict[str, Any]] = []
            for key, candidate in changes:
                request_item = context.requests[key]
                current = (
                    shifts[request_item.shift_type_id].symbol
                    if request_item.shift_type_id
                    else request_item.request_type.value
                )
                rendered.append(
                    {
                        "employee_id": key[0],
                        "employee_name": employees[key[0]].name,
                        "target_date": key[1].isoformat(),
                        "from": current,
                        "to_shift_type_id": candidate,
                        "to": shifts[candidate].symbol if candidate else "希望なし",
                    }
                )
            suggestions.append(
                {
                    "verified": True,
                    "changes": rendered,
                    "message": "この2セルを変更すると生成できる可能性があります。",
                }
            )

    timed_out = _remaining_seconds(started, limit_seconds) <= 0
    return {
        "status": "DIAGNOSED",
        "suggestions": suggestions,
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
            if suggestions
            else "時間内に検証済みの希望変更候補を発見できませんでした。勤務グループ・希望・禁止設定を確認してください。"
        ),
    }
