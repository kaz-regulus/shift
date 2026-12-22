from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from datetime import date
from itertools import product, islice, chain, combinations
from typing import Any
import time

from shift_planner.domain import RequestType, SolverStatus
from shift_planner.models import ShiftRequest
from shift_planner.services.solver import solve_context, staffing_count_bounds
from shift_planner.services.validator import validate_assignment_map
from shift_planner.services.search_control import active_search, publish_repair

PAID_REQUEST = "request:PAID_LEAVE"


def changed_context(context: Any, changes: dict[tuple[str, date], str | None]):
    requests = dict(context.requests)
    settings = dict(context.settings)
    for key, value in changes.items():
        if value is None:
            requests.pop(key, None)
            employee_id, target_date = key
            default = context.part_nth_weekday_defaults.get(
                (employee_id, (target_date.day - 1) // 7 + 1, target_date.weekday())
            )
            if default is None:
                default = context.part_weekly_defaults.get((employee_id, target_date.weekday()))
            if default is not None and default.request_type is not None:
                requests[key] = ShiftRequest(
                    period_id=context.period.id, employee_id=employee_id,
                    target_date=target_date, request_type=default.request_type,
                    shift_type_id=default.shift_type_id, source="PART_DEFAULT",
                )
            continue
        request = deepcopy(requests[key])
        request.request_type = RequestType.PAID_LEAVE if value == PAID_REQUEST else RequestType.SHIFT
        request.shift_type_id = None if value == PAID_REQUEST else value
        requests[key] = request
    adjustments = []
    for employee_id in {key[0] for key in changes}:
        units = sum(
            2 if r.request_type == RequestType.PAID_LEAVE else
            context.shifts_by_id[r.shift_type_id].paid_leave_units
            if r.request_type == RequestType.SHIFT and r.shift_type_id in context.shifts_by_id else 0
            for (eid, _), r in requests.items() if eid == employee_id
        )
        setting = settings[employee_id]
        if units > setting.paid_leave_target_units:
            settings[employee_id] = deepcopy(setting)
            settings[employee_id].paid_leave_target_units = units
            adjustments.append({"employee_id": employee_id, "from_units": setting.paid_leave_target_units, "to_units": units})
    return replace(context, requests=requests, settings=settings), adjustments


def staffing_excess_issues(context: Any) -> list[dict[str, Any]]:
    employees = {e.id: e for e in context.employees}
    fixed = dict(context.fixed_assignments)
    for key, request in context.requests.items():
        if request.request_type == RequestType.SHIFT and request.shift_type_id:
            fixed.setdefault(key, request.shift_type_id)
    groups = defaultdict(list)
    for (eid, day), sid in fixed.items():
        employee = employees.get(eid)
        shift = context.shifts_by_id.get(sid)
        if not employee or employee.excluded_from_staffing_count or not shift:
            continue
        credited = shift.credited_shift_id()
        if credited:
            request = context.requests.get((eid, day))
            groups[(day, credited)].append({
                "employee_id": eid, "employee_name": employee.name,
                "target_date": day.isoformat(), "shift_symbol": shift.symbol,
                "shift_type_id": sid, "source": request.source if request else "FIXED",
                "editable": bool(request and request.source in {"UI", "EXCEL"}
                                 and (eid, day) not in context.fixed_assignments),
            })
    issues = []
    for (day, sid), (required, exact) in staffing_count_bounds(context).items():
        rows = groups.get((day, sid), [])
        if not exact or len(rows) <= required:
            continue
        symbol = context.shifts_by_id[sid].symbol
        issues.append({
            "code": "FIXED_STAFFING_EXCESS", "severity": "ERROR", "confidence": "HIGH",
            "category": "確定原因", "title": "固定勤務が必要人数を超えています",
            "target_date": day.isoformat(), "shift_type_id": sid,
            "required_count": required, "fixed_count": len(rows), "excess_count": len(rows)-required,
            "request_conflicts": rows,
            "message": f"{day} {symbol}: 必要{required}名に対して固定{len(rows)}名です。"
                       + "、".join(row["employee_name"] for row in rows),
            "suggestion": f"{len(rows)-required}名分の希望・曜日既定・固定勤務を見直してください。"
                          "曜日既定は明示希望による必要人数加算の対象外です。",
        })
    return issues


def probe_repairs(context: Any, issues: list[dict[str, Any]], *, started: float, limit: float):
    """Resolve proven excesses first, then test one additional request change."""
    branches = []
    for issue in issues:
        rows = [r for r in issue["request_conflicts"] if r["editable"]]
        if len(rows) < issue["excess_count"]:
            return [], {"single_probes": 0, "combination_probes": 0}, False
        keys = [(r["employee_id"], date.fromisoformat(r["target_date"])) for r in rows]
        branches.append(list(islice(combinations(keys, issue["excess_count"]), 12)))
    seeds = [dict.fromkeys(chain.from_iterable(groups)) for groups in islice(product(*branches), 12)] if branches else [{}]
    stats = {"single_probes": 0, "combination_probes": 0, "requests_considered": 0,
             "excess_only_infeasible_probes": 0}
    options = []
    employees = {e.id: e for e in context.employees}
    candidates = [(key, PAID_REQUEST) for key, r in sorted(context.requests.items())
                  if r.source in {"UI", "EXCEL"} and r.request_type == RequestType.OFF
                  and key not in context.fixed_assignments]
    stats["requests_considered"] = len(candidates)
    trials = chain(seeds if branches else [],
                   ({**seed, key: value} for key, value in candidates for seed in seeds if key not in seed))
    for changes in trials:
        remaining = limit - (time.monotonic() - started)
        if remaining <= 1 or len(options) >= 3:
            break
        stats["single_probes" if len(changes) == 1 else "combination_probes"] += 1
        trial, adjustments = changed_context(context, changes)
        result = solve_context(trial, phase=5, time_limit_seconds=min(3, remaining), optimize=False)
        if result.status == SolverStatus.INFEASIBLE and active_search.get():
            active_search.get().tested.add(frozenset(changes.items()))
        if result.status not in {SolverStatus.SUCCESS, SolverStatus.FEASIBLE_TIMEOUT}:
            if branches and changes in seeds and result.status == SolverStatus.INFEASIBLE:
                stats["excess_only_infeasible_probes"] += 1
            continue
        errors, _ = validate_assignment_map(trial, result.assignments, result.extra_early)
        if errors:
            continue
        rendered = []
        for (eid, day), value in changes.items():
            old = context.requests[(eid, day)]
            before = context.shifts_by_id[old.shift_type_id].symbol if old.shift_type_id else "休" if old.request_type == RequestType.OFF else "有休"
            rendered.append({"employee_id": eid, "employee_name": employees[eid].name,
                             "target_date": day.isoformat(), "from": before,
                             "to": "有休" if value == PAID_REQUEST else "希望なし（曜日既定があれば既定に戻す）",
                             "to_request_type": "PAID_LEAVE" if value == PAID_REQUEST else None})
        impact = " / ".join(f"{employees[a['employee_id']].name}の有休目標 {a['from_units']/2:g}→{a['to_units']/2:g}日" for a in adjustments)
        options.append({"verified": True, "validation_errors": [], "changes": rendered,
                        "paid_leave_adjustments": adjustments, "scope": "ALL_CONSTRAINTS",
                        "resolved_issue_codes": [i["code"] for i in issues],
                        "reason": "変更後の希望と有休目標で生成成功し、独立検証エラー0件を確認しました。",
                        "impact": impact or "希望の変更のみ。保存データは変更していません。",
                        "message": f"この{len(changes)}件をまとめて変更すると生成可能です。"})
        publish_repair(options[-1])
    return options, stats, limit - (time.monotonic() - started) <= 1
