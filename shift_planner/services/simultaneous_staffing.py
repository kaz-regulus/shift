from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, timedelta
from typing import Any

from shift_planner.domain import EmploymentType, RequestType, ShiftCategory
from shift_planner.models import Employee
from shift_planner.services.restrictions import is_explicit_shift_request, requested_recovery_work, shift_restriction_reasons
from shift_planner.services.scheduling_context import SchedulingContext, start_post_night_requests
from shift_planner.services.search_control import publish_finding
from shift_planner.services.solver import (
    _eligible_shift,
    _ordinary_day_check,
    night_recovery_shift_ids,
    staffing_count_bounds,
)


def saturated_staffing(context: SchedulingContext, bounds=None) -> dict[tuple[date, str], set[str]]:
    """完全一致の枠が埋まった日と、引き続き算入できる固定職員を返す。"""
    from shift_planner.services.staffing_overrides import fixed_staffing

    fixed = fixed_staffing(context)
    if bounds is None:
        bounds = staffing_count_bounds(context)
    return {
        key: set(fixed.get(key, {})) for key, (required, exact) in bounds.items()
        if exact and len(fixed.get(key, {})) >= required
    }


def staffing_candidate(context, employee, day, shift, saturated):
    if not employee.is_available(day):
        return False
    key = employee.id, day
    fixed = context.fixed_assignments.get(key)
    if fixed and fixed != shift.id:
        return False
    request = context.requests.get(key)
    if request and request.request_type == RequestType.SHIFT:
        if request.shift_type_id != shift.id:
            return False
    elif request and (
        request.request_type != RequestType.GENERIC_NIGHT or shift.category != ShiftCategory.NIGHT
    ):
        return False
    reserved = saturated.get((day, shift.credited_shift_id()))
    if not employee.excluded_from_staffing_count and reserved is not None and employee.id not in reserved:
        return False
    return _eligible_shift(context, employee, day, shift, 5, {})


def _employee_domains(
    context: SchedulingContext, employee: Employee, *, ordinary_day=None,
) -> tuple[dict[date, set[str]], dict[date, dict[str, str]]]:
    """A superset of feasible assignments: only proven local conflicts remove edges.

    Matching these domains cannot prove whole-period feasibility. In particular,
    holiday totals and consecutive-work limits are still left to the solver.
    """
    shifts = context.shifts_by_id
    codes = context.shifts_by_code
    rest = codes.get("REST") or codes.get("SHIFT_REST")
    paid = codes.get("PAID") or codes.get("SHIFT_PAID_LEAVE")
    domains: dict[date, set[str]] = {}
    reasons: dict[date, dict[str, str]] = defaultdict(dict)

    def restrict(day: date, allowed: set[str], reason: str) -> bool:
        if day not in domains:
            return False
        removed = domains[day] - allowed
        for shift_id in removed:
            reasons[day][shift_id] = reason
        domains[day] -= removed
        return bool(removed)

    if ordinary_day is None:
        ordinary_day = _ordinary_day_check(context)
    template = None
    for day in context.dates:
        available = employee.is_available(day)
        reusable = available and ordinary_day(employee.id, day)
        request = context.requests.get((employee.id, day))
        if reusable and template is not None:
            domains[day] = template[0].copy()
            reasons[day] = template[1].copy()
        else:
            domains[day] = set()
            for shift in context.shifts:
                if not available:
                    reasons[day][shift.id] = "生成対象外または在籍期間外"
                elif employee.excluded_from_staffing_count:
                    reasons[day][shift.id] = "必須人数にカウントしない職員"
                elif _eligible_shift(context, employee, day, shift, 5, {}):
                    domains[day].add(shift.id)
                else:
                    explicit = is_explicit_shift_request(request, shift.id)
                    details = shift_restriction_reasons(
                        context, employee, day, shift, phase=5,
                        request_mode=explicit or context.fixed_assignments.get((employee.id, day)) == shift.id,
                        ignore_employee_bans=explicit,
                        ignore_floor_restriction=explicit,
                    )
                    reasons[day][shift.id] = (
                        "、".join(item.reason for item in details)
                        or "希望・勤務種既定などの自動配置条件を満たさない勤務"
                    )

        # 希望・パート既定・夜勤系列による絞り込みは日別のコピーにだけ適用する。
        if reusable and template is None:
            template = domains[day].copy(), reasons[day].copy()
        fixed = context.fixed_assignments.get((employee.id, day))
        if fixed:
            restrict(day, {fixed}, f"固定勤務（{shifts[fixed].symbol if fixed in shifts else fixed}）")
        if request:
            if request.request_type == RequestType.OFF and rest:
                restrict(day, {rest.id}, "希望休")
            elif request.request_type == RequestType.PAID_LEAVE and paid:
                restrict(day, {request.shift_type_id or paid.id}, "有休希望")
            elif request.request_type == RequestType.SHIFT and request.shift_type_id:
                shift = shifts.get(request.shift_type_id)
                restrict(day, {request.shift_type_id}, f"勤務希望（{shift.symbol if shift else request.shift_type_id}）")
            elif request.request_type == RequestType.GENERIC_NIGHT:
                restrict(day, {s.id for s in context.shifts if s.category == ShiftCategory.NIGHT}, "夜勤希望")
        elif employee.employment_type == EmploymentType.PART_TIME and rest:
            pattern = context.part_patterns.get((employee.id, day.weekday()))
            if pattern and (employee.id, day) not in context.part_default_suppressions:
                shift = shifts.get(pattern.shift_type_id)
                restrict(day, {pattern.shift_type_id}, f"パート曜日既定（{shift.symbol if shift else pattern.shift_type_id}）")
            else:
                restrict(day, {rest.id}, "パートの曜日既定がない日・既定抑止日の休み")

    # Use the same boundary and recovery alternatives as generation. Never assume
    # recovery means REST only: paid leave and permitted after-night work remain.
    start = context.period.start_date
    boundary: dict[date, str] = {}
    previous = context.previous_assignments.get((employee.id, start - timedelta(days=1)))
    before = context.previous_assignments.get((employee.id, start - timedelta(days=2)))
    if previous and previous.shift_type.category == ShiftCategory.NIGHT:
        if previous.shift_type.successor_day1_id:
            boundary[start] = previous.shift_type.successor_day1_id
    if previous and previous.is_after_night_work and rest and not requested_recovery_work(context, employee.id, start):
        boundary[start] = rest.id
    if not context.has_previous_final_version:
        initial_post = start_post_night_requests(context).get((employee.id, start))
        if initial_post:
            boundary[start] = initial_post
    if before and before.shift_type.category == ShiftCategory.NIGHT and rest and paid:
        restrict(start, {rest.id, paid.id} | requested_recovery_work(context, employee.id, start), "前期間の夜勤に伴う休み・有休")
    for day, shift_id in boundary.items():
        restrict(day, {shift_id}, "前期間の夜勤・初日の明け希望による固定")
        if shift_id in shifts and shifts[shift_id].category == ShiftCategory.POST_NIGHT:
            recovery = day + timedelta(days=1)
            restrict(recovery, night_recovery_shift_ids(context, employee, recovery, 5), "初日の明けに伴う翌日の休み・有休等")

    # An implication (left in trigger -> right in allowed) can safely prune both
    # ends. Leave empty domains to precheck; do not spread an unrelated conflict.
    implications: list[tuple[date, set[str], date, set[str], str]] = []
    for day in context.dates:
        for shift in context.shifts:
            if shift.category == ShiftCategory.NIGHT:
                next_day = day + timedelta(days=1)
                if shift.successor_day1_id and next_day in domains:
                    implications.append((day, {shift.id}, next_day, {shift.successor_day1_id}, "夜勤と翌日の明けが必要"))
                recovery = day + timedelta(days=2)
                if recovery in domains:
                    implications.append((day, {shift.id}, recovery, night_recovery_shift_ids(context, employee, recovery, 5), "夜勤後の休み・有休等が必要"))
            elif shift.category == ShiftCategory.POST_NIGHT and boundary.get(day) != shift.id:
                prior = day - timedelta(days=1)
                predecessors = {s.id for s in context.shifts if s.category == ShiftCategory.NIGHT and s.successor_day1_id == shift.id}
                if prior in domains:
                    implications.append((day, {shift.id}, prior, predecessors, "明けの前日に対応する夜勤が必要"))
                else:
                    restrict(day, domains[day] - {shift.id}, "前期間に対応する夜勤がない明け")

    changed = True
    while changed:
        changed = False
        for left, trigger, right, allowed, reason in implications:
            if not domains[left] or not domains[right]:
                continue
            if domains[left] <= trigger:
                changed |= restrict(right, allowed, f"{left.isoformat()}: {reason}")
            if domains[right] and domains[right].isdisjoint(allowed):
                changed |= restrict(left, domains[left] - trigger, f"{right.isoformat()}: {reason}が、希望・固定・配置条件と競合")
    return domains, reasons


def deficient_shifts(
    demands: dict[str, int], candidates: dict[str, set[str]],
) -> set[str]:
    """Return a Hall-deficient set via the residual graph of maximum flow.

    Shift capacities avoid expanding large staffing counts into individual slots.
    Employees have capacity one, regardless of how many shifts they can cover.
    """
    source, sink = ("source", ""), ("sink", "")
    residual: dict[tuple[str, str], dict[tuple[str, str], int]] = defaultdict(dict)

    def edge(left: tuple[str, str], right: tuple[str, str], capacity: int) -> None:
        residual[left][right] = capacity
        residual[right][left] = 0

    total = sum(demands.values())
    employees: set[str] = set()
    for shift_id, count in sorted(demands.items()):
        if count <= 0:
            continue
        node = ("shift", shift_id)
        edge(source, node, count)
        for employee_id in sorted(candidates.get(shift_id, set())):
            edge(node, ("employee", employee_id), total + 1)
            employees.add(employee_id)
    for employee_id in sorted(employees):
        edge(("employee", employee_id), sink, 1)

    while True:
        parents: dict[tuple[str, str], tuple[str, str] | None] = {source: None}
        queue = deque([source])
        while queue and sink not in parents:
            left = queue.popleft()
            for right, capacity in residual[left].items():
                if capacity > 0 and right not in parents:
                    parents[right] = left
                    queue.append(right)
        if sink not in parents:
            return {node[1] for node in parents if node[0] == "shift"}
        node = sink
        while (parent := parents[node]) is not None:
            residual[parent][node] -= 1
            residual[node][parent] += 1
            node = parent


def simultaneous_staffing_summary(
    context: SchedulingContext,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    bounds = staffing_count_bounds(context)
    aliases: dict[str, list[str]] = defaultdict(list)
    shifts = context.shifts_by_id
    for shift in context.shifts:
        credited = shift.credited_shift_id()
        if credited is not None:
            aliases[credited].append(shift.id)
    ordinary_day = _ordinary_day_check(context)
    employee_domains = {
        e.id: _employee_domains(context, e, ordinary_day=ordinary_day) for e in context.employees
    }
    issues, recommendations, checked = [], [], []
    for day in context.dates:
        demands = {sid: count for (d, sid), (count, _) in bounds.items() if d == day and count > 0}
        candidates = {
            sid: {e.id for e in context.employees if employee_domains[e.id][0][day].intersection(aliases[sid])}
            for sid in demands
        }
        deficient = deficient_shifts(demands, candidates)
        checked.append({
            "type": "SIMULTANEOUS_STAFFING", "target_date": day.isoformat(),
            "message": f"{day.isoformat()}: 勤務区分別の必要人数を1人1勤務で同時充足できるか確認"
            + ("（不足あり）" if deficient else "（単日候補上の不足なし。期間全体の生成成功を保証するものではありません）"),
        })
        if not deficient:
            continue
        members = sorted(deficient, key=lambda sid: (shifts[sid].display_order if sid in shifts else 0, sid))
        symbols = {sid: shifts[sid].symbol if sid in shifts else sid for sid in members}
        candidate_ids = set().union(*(candidates[sid] for sid in members))
        required = sum(demands[sid] for sid in members)
        excluded = []
        for employee in context.employees:
            if employee.id in candidate_ids:
                continue
            reasons = employee_domains[employee.id][1][day]
            excluded.append({
                "employee_id": employee.id, "employee_name": employee.name,
                "reasons": list(dict.fromkeys(
                    f"{shifts[alias].symbol}: {reasons.get(alias, '配置条件を満たしません')}"
                    for sid in members for alias in aliases[sid]
                )),
            })
        issues.append({
            "code": "SIMULTANEOUS_STAFFING_SHORTAGE", "severity": "ERROR",
            "confidence": "HIGH", "category": "確定原因", "target_date": day.isoformat(),
            "title": "複数勤務を同時に満たす人員が不足しています",
            "message": f"{day.isoformat()}は対象勤務に合計{required}名必要ですが、"
            f"候補職員を重複せず数えると最大{len(candidate_ids)}名で、{required - len(candidate_ids)}名不足します。",
            "required_count": required, "candidate_count": len(candidate_ids),
            "assignable_count": len(candidate_ids), "shortage_count": required - len(candidate_ids),
            "member_shifts": [symbols[sid] for sid in members],
            "shift_requirements": [{"shift_type_id": sid, "shift_symbol": symbols[sid], "required_count": demands[sid]} for sid in members],
            "candidate_employees": [
                {"employee_id": e.id, "employee_name": e.name,
                 "shift_symbols": [symbols[sid] for sid in members if e.id in candidates[sid]]}
                for e in context.employees if e.id in candidate_ids
            ],
            "excluded_employees": excluded,
        })
        recommendations.append({
            "code": "REVIEW_SIMULTANEOUS_STAFFING", "title": f"{day.isoformat()}の配置可能職員を確認する",
            "message": "候補にならない職員の別勤務希望・希望休・有休・配置条件を確認してください。"
            "勤務グループ人数を下げるだけでは、この勤務区分別必要人数の不足は解消しません。"
            "単日の不足を解消しても、期間全体で生成できるかは再検証が必要です。",
        })
        publish_finding(issues[-1], recommendations[-1])
    return issues, recommendations, checked
