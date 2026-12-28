from datetime import date, timedelta
from itertools import permutations
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from shift_planner.db import get_session
from shift_planner.domain import EmploymentType, Floor, RequestType, ShiftCategory, SolverStatus
from shift_planner.models import Assignment, Employee, ExternalNightLeader, PeriodEmployeeSetting, SchedulePeriod, ShiftRequest, ShiftType
from shift_planner.services import diagnostics
from shift_planner.services.scheduling_context import StaffingGroupConstraint, load_context
from shift_planner.services.simultaneous_staffing import _employee_domains, deficient_shifts, simultaneous_staffing_summary
from shift_planner.services.solver import solve_context, staffing_count_bounds
from shift_planner.services.validator import validate_assignment_map


@pytest.fixture
def staffing_case(app):
    with app.app_context():
        session = get_session()
        shifts = {s.code: s for s in session.scalars(select(ShiftType))}
        for shift in shifts.values():
            shift.requires_one_staffing = False
        period = SchedulePeriod(start_date=date(2026, 9, 16), end_date=date(2026, 9, 16))
        employees = [Employee(
            code=f"CANDIDATE_{i}", name=f"検証職員{i}", primary_floor=Floor.FLOOR_4,
            employment_type=EmploymentType.FULL_TIME, can_work_night=True,
            can_be_night_leader=True, can_after_night_work=False,
            night_min=0, night_target=0, night_max=4,
        ) for i in range(4)]
        session.add_all([period, *employees])
        session.flush()
        session.add_all([PeriodEmployeeSetting(
            period_id=period.id, employee_id=e.id, holiday_target_units=0, paid_leave_target_units=0,
        ) for e in employees])
        session.commit()
        context = load_context(session, period.id)
        context.staffing = {(period.start_date, shifts[code].id): 1 for code in ("4_EARLY", "4_DAY", "4_LATE", "4_NIGHT")}
        yield session, context, employees, shifts


def request(context, employee, day, shift=None, kind=RequestType.SHIFT, source="UI"):
    context.requests[(employee.id, day)] = ShiftRequest(
        period_id=context.period.id, employee_id=employee.id, target_date=day,
        request_type=kind, shift_type_id=shift.id if shift else None, source=source,
    )


def extend(context, days):
    context.dates = [context.period.start_date + timedelta(days=i) for i in range(days)]
    context.period.end_date = context.dates[-1]


def test_ordinary_domains_match_uncached_with_exceptions(staffing_case):
    _, ctx, employees, shifts = staffing_case
    extend(ctx, 7)
    employee = employees[0]
    sid = shifts["4_DAY"].id
    ctx.staffing_exceptions[ctx.dates[1], sid] = None
    request(ctx, employee, ctx.dates[2], kind=RequestType.OFF)
    ctx.fixed_assignments[employee.id, ctx.dates[3]] = sid
    expected = _employee_domains(ctx, employee, ordinary_day=lambda *_: False)
    domains, reasons = _employee_domains(ctx, employee)
    assert (domains, reasons) == expected
    assert sid not in domains[ctx.dates[1]]
    assert sid in domains[ctx.dates[0]] and sid in domains[ctx.dates[-1]]
    assert domains[ctx.dates[0]] is not domains[ctx.dates[-1]]
    assert reasons[ctx.dates[0]] is not reasons[ctx.dates[-1]]


def test_overlap_shortage_reports_four_shifts_three_employees(staffing_case):
    _, context, employees, shifts = staffing_case
    context.employees = employees[:3]
    issues, recommendations, checked = simultaneous_staffing_summary(context)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["code"] == "SIMULTANEOUS_STAFFING_SHORTAGE"
    assert issue["required_count"] == 4
    assert issue["assignable_count"] == issue["candidate_count"] == 3
    assert issue["shortage_count"] == 1
    assert len(issue["shift_requirements"]) == 4
    assert {e["employee_id"] for e in issue["candidate_employees"]} == {e.id for e in employees[:3]}
    assert all(len(e["shift_symbols"]) == 4 for e in issue["candidate_employees"])
    assert recommendations and checked
    assert solve_context(context, phase=5, time_limit_seconds=2, optimize=False).status == SolverStatus.INFEASIBLE


def test_feasible_overlap_is_not_reported_and_independently_validates(staffing_case):
    _, context, _, _ = staffing_case
    assert simultaneous_staffing_summary(context)[0] == []
    result = solve_context(context, phase=5, time_limit_seconds=3, optimize=False)
    assert result.status in {SolverStatus.SUCCESS, SolverStatus.FEASIBLE_TIMEOUT}, result.message
    assert validate_assignment_map(context, result.assignments)[0] == []


def test_hall_subset_found_even_when_overall_union_is_sufficient():
    assert deficient_shifts({"A": 1, "B": 1, "C": 1}, {"A": {"1"}, "B": {"1"}, "C": {"2", "3", "4"}}) == {"A", "B"}
    assert deficient_shifts({"A": 2, "B": 1}, {"A": {"1", "2"}, "B": {"1", "2", "3"}}) == set()
    assert deficient_shifts({"A": 1000000}, {"A": {"1"}}) == {"A"}
    assert deficient_shifts({}, {}) == set()


def test_matching_agrees_with_exhaustive_three_employee_assignments():
    shifts, employees = ["A", "B", "C"], ["1", "2", "3"]
    for mask in range(1 << 9):
        candidates = {
            shift: {employee for j, employee in enumerate(employees) if mask & (1 << (i * 3 + j))}
            for i, shift in enumerate(shifts)
        }
        feasible = any(all(employee in candidates[shift] for shift, employee in zip(shifts, assignment))
                       for assignment in permutations(employees))
        deficient = deficient_shifts(dict.fromkeys(shifts, 1), candidates)
        assert bool(deficient) != feasible
        if deficient:
            assert len(set().union(*(candidates[shift] for shift in deficient))) < len(deficient)


def test_count_excluded_staff_and_off_requests_have_named_reasons(staffing_case):
    _, context, employees, _ = staffing_case
    employees[0].excluded_from_staffing_count = True
    request(context, employees[1], context.dates[0], kind=RequestType.OFF)
    issue = simultaneous_staffing_summary(context)[0][0]
    excluded = {e["employee_id"]: e for e in issue["excluded_employees"]}
    assert all("必須人数にカウントしない" in r for r in excluded[employees[0].id]["reasons"])
    assert all("希望休" in r for r in excluded[employees[1].id]["reasons"])
    assert issue["shortage_count"] == 2


@pytest.mark.parametrize("kind", [RequestType.SHIFT, RequestType.PAID_LEAVE])
def test_paid_leave_after_night_does_not_remove_requested_night(staffing_case, kind):
    _, context, employees, shifts = staffing_case
    extend(context, 3)
    employee = employees[0]
    request(context, employee, context.dates[0], shifts["4_NIGHT"])
    request(context, employee, context.dates[2], shifts["PAID"] if kind == RequestType.SHIFT else None, kind)
    domains, reasons = _employee_domains(context, employee)
    assert domains[context.dates[0]] == {shifts["4_NIGHT"].id}
    assert domains[context.dates[1]] == {shifts["POST_NIGHT"].id}
    assert domains[context.dates[2]] == {shifts["PAID"].id}
    assert "夜勤" in reasons[context.dates[1]][shifts["4_EARLY"].id]


def test_next_day_off_removes_only_night_candidates(staffing_case):
    _, context, employees, shifts = staffing_case
    extend(context, 2)
    request(context, employees[0], context.dates[1], kind=RequestType.OFF)
    domains, reasons = _employee_domains(context, employees[0])
    assert shifts["4_NIGHT"].id not in domains[context.dates[0]]
    assert shifts["4_EARLY"].id in domains[context.dates[0]]
    assert "翌日の明け" in reasons[context.dates[0]][shifts["4_NIGHT"].id]


@pytest.mark.parametrize("explicit", [True, False])
def test_allowed_after_night_work_is_kept(staffing_case, explicit):
    _, context, employees, shifts = staffing_case
    extend(context, 3)
    employee = employees[0]
    employee.can_after_night_work = True
    request(context, employee, context.dates[0], shifts["4_NIGHT"])
    if explicit:
        request(context, employee, context.dates[2], shifts["4_DAY"])
    domains, _ = _employee_domains(context, employee)
    assert shifts["4_DAY" if explicit else "4_EARLY"].id in domains[context.dates[2]]


def test_start_boundary_and_virtual_post_night(staffing_case):
    _, context, employees, shifts = staffing_case
    extend(context, 2)
    employee = employees[0]
    request(context, employee, context.dates[0], shifts["POST_NIGHT"])
    domains, _ = _employee_domains(context, employee)
    assert domains[context.dates[0]] == {shifts["POST_NIGHT"].id}
    assert domains[context.dates[1]] == {shifts["REST"].id, shifts["PAID"].id}
    context.requests.clear()
    context.has_previous_final_version = True
    context.previous_assignments[(employee.id, context.dates[0] - timedelta(days=1))] = Assignment(
        shift_type=shifts["4_NIGHT"], shift_type_id=shifts["4_NIGHT"].id, is_after_night_work=False,
    )
    domains, _ = _employee_domains(context, employee)
    assert domains[context.dates[0]] == {shifts["POST_NIGHT"].id}


@pytest.mark.parametrize("source,allowed", [("UI", True), ("EXCEL", True), ("PART_DEFAULT", False)])
def test_explicit_ban_override_same_as_generation(staffing_case, source, allowed):
    _, context, employees, shifts = staffing_case
    employee, day, shift = employees[0], context.dates[0], shifts["4_NIGHT"]
    context.category_bans.add((employee.id, ShiftCategory.NIGHT))
    request(context, employee, day, shift, source=source)
    domains, _ = _employee_domains(context, employee)
    assert (shift.id in domains[day]) == allowed


@pytest.mark.parametrize("source,allowed", [("UI", True), ("EXCEL", True), ("PART_DEFAULT", False)])
def test_explicit_floor_override_same_as_generation(staffing_case, source, allowed):
    _, context, employees, shifts = staffing_case
    employee, day, shift = employees[0], context.dates[0], shifts["4_DAY"]
    employee.primary_floor = Floor.FLOOR_3
    employee.can_cross_floor_support = False
    request(context, employee, day, shift, source=source)

    domains, _ = _employee_domains(context, employee)

    assert (shift.id in domains[day]) == allowed


def test_part_time_pattern_suppression_and_request(staffing_case):
    _, context, employees, shifts = staffing_case
    employee, day = employees[0], context.dates[0]
    employee.employment_type = EmploymentType.PART_TIME
    context.part_patterns[(employee.id, day.weekday())] = SimpleNamespace(shift_type_id=shifts["4_EARLY"].id)
    assert _employee_domains(context, employee)[0][day] == {shifts["4_EARLY"].id}
    context.part_default_suppressions.add((employee.id, day))
    assert _employee_domains(context, employee)[0][day] == {shifts["REST"].id}
    request(context, employee, day, shifts["4_DAY"])
    assert _employee_domains(context, employee)[0][day] == {shifts["4_DAY"].id}


def test_fixed_work_and_permitted_cross_floor_support(staffing_case):
    _, context, employees, shifts = staffing_case
    employee, day = employees[0], context.dates[0]
    employee.primary_floor = Floor.FLOOR_3
    employee.can_cross_floor_support = True
    # Diagnosis must use the most permissive generation phase, not phase 1.
    assert shifts["4_DAY"].id in _employee_domains(context, employee)[0][day]
    context.fixed_assignments[(employee.id, day)] = shifts["3_DAY"].id
    domains, reasons = _employee_domains(context, employee)
    assert domains[day] == {shifts["3_DAY"].id}
    assert "固定勤務" in reasons[day][shifts["4_DAY"].id]


def test_half_day_permission_does_not_remove_explicit_requests(staffing_case):
    _, context, employees, shifts = staffing_case
    employee, day = employees[0], context.dates[0]
    employee.can_auto_half_day = False
    request(context, employee, day, shifts["EARLY_REST"])
    assert _employee_domains(context, employee)[0][day] == {shifts["EARLY_REST"].id}


def test_aliases_request_minimum_and_overlapping_groups_are_not_double_counted(staffing_case):
    _, context, employees, shifts = staffing_case
    day, early = context.dates[0], shifts["4_EARLY"]
    alias = shifts["EARLY_REST"]
    alias.staffing_credit_shift_id = early.id
    alias.counts_toward_staffing = True
    alias.request_only = True
    request(context, employees[0], day, alias)
    context.staffing = {(day, early.id): 1}
    context.staffing_groups = [StaffingGroupConstraint(str(i), "重複グループ", day, 1, (early.id,)) for i in range(3)]
    assert staffing_count_bounds(context)[(day, early.id)] == (1, True)
    assert simultaneous_staffing_summary(context)[0] == []
    request(context, employees[1], day, alias)
    assert staffing_count_bounds(context)[(day, early.id)] == (2, True)
    employees[1].excluded_from_staffing_count = True
    assert staffing_count_bounds(context)[(day, early.id)] == (1, True)
    context.staffing = {}
    context.requests.clear()
    assert staffing_count_bounds(context)[(day, early.id)] == (0, False)
    assert simultaneous_staffing_summary(context)[0] == []


def test_external_leader_removes_internal_leader_demand(staffing_case):
    session, context, _, shifts = staffing_case
    leader, day = shifts["NIGHT_LEADER"], context.dates[0]
    leader.requires_one_staffing = True
    session.add(ExternalNightLeader(period_id=context.period.id, target_date=day, name="検証リーダー"))
    session.commit()
    context = load_context(session, context.period.id)
    assert staffing_count_bounds(context)[(day, leader.id)] == (0, True)


def test_diagnosis_returns_proof_without_expensive_probes_or_db_changes(staffing_case, monkeypatch):
    session, context, employees, _ = staffing_case
    context.employees = employees[:3]
    before = "\n".join(session.connection().connection.driver_connection.iterdump())
    monkeypatch.setattr(diagnostics, "load_context", lambda *_: context)
    monkeypatch.setattr(diagnostics, "solve_context", lambda *_a, **_k: pytest.fail("expensive probe must not run"))
    result = diagnostics.diagnose_infeasible(context.period.id, time_limit_seconds=1)
    after = "\n".join(session.connection().connection.driver_connection.iterdump())
    assert before == after
    assert result["diagnostic_issues"][0]["code"] == "SIMULTANEOUS_STAFFING_SHORTAGE"
    assert result["status"] == "DIAGNOSED"
    assert not result["timed_out"]


def test_unknown_whole_period_limits_do_not_remove_candidates(staffing_case):
    _, context, employees, _ = staffing_case
    # An impossible personal target is not evidence that a particular shift edge
    # is impossible. Leave it to precheck/CP-SAT rather than fabricating shortages.
    context.settings[employees[0].id].holiday_target_units = 100
    assert simultaneous_staffing_summary(context)[0] == []


def test_diagnostic_api_keeps_target_adjustments_as_preview(staffing_case, app):
    session, context, employees, shifts = staffing_case
    for code in ("4_EARLY", "4_DAY", "4_LATE", "4_NIGHT"):
        shifts[code].requires_one_staffing = True
    session.add(ShiftRequest(
        period_id=context.period.id, employee_id=employees[0].id,
        target_date=context.dates[0], request_type=RequestType.PAID_LEAVE, source="UI",
    ))
    session.commit()
    before = "\n".join(session.connection().connection.driver_connection.iterdump())
    response = app.test_client().post(f"/api/periods/{context.period.id}/diagnose")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["adjustments_preview_only"]
    assert payload["paid_leave_adjustments"]
    assert "設定は変更していません" in payload["paid_leave_adjustment_message"]
    issue = next(i for i in payload["diagnostic_issues"] if i["code"] == "SIMULTANEOUS_STAFFING_SHORTAGE")
    assert issue["required_count"] == 4
    assert issue["candidate_count"] == 3
    assert len(issue["excluded_employees"]) == 1
    after = "\n".join(get_session().connection().connection.driver_connection.iterdump())
    assert before == after
