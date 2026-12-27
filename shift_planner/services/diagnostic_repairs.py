from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import date
from typing import Any
import time

from shift_planner.domain import RequestType, SolverStatus
from shift_planner.models import ShiftRequest
from shift_planner.services.solver import solve_context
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


def probe_repairs(context: Any, *, started: float, limit: float):
    """Test paid leave alternatives without releasing fixed shifts."""
    stats = {"single_probes": 0, "combination_probes": 0}
    options = []
    employees = {e.id: e for e in context.employees}
    candidates = [key for key, r in sorted(context.requests.items())
                  if r.source in {"UI", "EXCEL"} and r.request_type == RequestType.OFF
                  and key not in context.fixed_assignments]
    stats["requests_considered"] = len(candidates)
    for eid, day in candidates:
        changes = {(eid, day): PAID_REQUEST}
        remaining = limit - (time.monotonic() - started)
        if remaining <= 1 or len(options) >= 3:
            break
        stats["single_probes"] += 1
        trial, adjustments = changed_context(context, changes)
        result = solve_context(trial, phase=5, time_limit_seconds=min(3, remaining), optimize=False)
        if result.status == SolverStatus.INFEASIBLE and active_search.get():
            active_search.get().tested.add(frozenset(changes.items()))
        if result.status not in {SolverStatus.SUCCESS, SolverStatus.FEASIBLE_TIMEOUT}:
            continue
        errors, _ = validate_assignment_map(trial, result.assignments, result.extra_early)
        if errors:
            continue
        rendered = [{"employee_id": eid, "employee_name": employees[eid].name,
                     "target_date": day.isoformat(), "from": "休",
                     "to": "有休", "to_request_type": "PAID_LEAVE"}]
        impact = " / ".join(f"{employees[a['employee_id']].name}の有休目標 {a['from_units']/2:g}→{a['to_units']/2:g}日" for a in adjustments)
        options.append({"verified": True, "validation_errors": [], "changes": rendered,
                        "paid_leave_adjustments": adjustments, "scope": "ALL_CONSTRAINTS",
                        "resolved_issue_codes": [],
                        "reason": "変更後の希望と有休目標で生成成功し、独立検証エラー0件を確認しました。",
                        "impact": impact or "希望の変更のみ。保存データは変更していません。",
                        "message": f"この{len(changes)}件をまとめて変更すると生成可能です。"})
        publish_repair(options[-1])
    return options, stats, limit - (time.monotonic() - started) <= 1
