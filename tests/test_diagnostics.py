from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace

from shift_planner.domain import RequestType, SolverStatus
from shift_planner.services import diagnostics
from shift_planner.db import get_session
from shift_planner.services.employee_checks import _staffing
from shift_planner.services.scheduling_context import load_context
from shift_planner.services.staffing_group_relaxations import validate_staffing_group_relaxations


@dataclass
class FakeGroup:
    rule_id: str
    name: str
    target_date: date
    min_count: int
    member_shift_type_ids: tuple[str, ...]


@dataclass
class FakeContext:
    staffing_groups: list[FakeGroup]
    shifts_by_id: dict[str, object]


@dataclass
class FakeRequestContext:
    dates: list[date]
    requests: dict[tuple[str, date], object]
    employees: list[object]
    shifts_by_id: dict[str, object]


def test_disabled_shift_and_group_diagnostics(app, simple_period):
    with app.app_context():
        ctx = load_context(get_session(), simple_period)
        day = ctx.dates[0]
        sid = ctx.shifts_by_code["3_DAY"].id
        group = FakeGroup("rule", "日勤", day, 2, (sid,))
        ctx.staffing_groups[:] = [group]
        ctx.staffing_exceptions[day, sid] = None
        code = "STAFFING_GROUP_CANDIDATE_SHORTAGE"
        assert any(row["code"] == code for row in diagnostics.precheck_context(ctx)["warnings"])
        assert any(row["code"] == code for row in _staffing(ctx))
        assert diagnostics._staffing_group_summary(ctx)[0][0]["candidate_count"] == 0

        ctx.requests[ctx.employees[0].id, day] = SimpleNamespace(
            request_type=RequestType.SHIFT, shift_type_id=sid, source="UI",
        )
        shortage = diagnostics._staffing_group_summary(ctx)[0][0]
        assert shortage["candidate_count"] == shortage["fixed_count"] == 1
        assert next(row for row in _staffing(ctx) if row["code"] == code)["shortage"] == 1

        item = SimpleNamespace(rule_id=group.rule_id, target_date=day, min_count=1)
        _, metadata, error = validate_staffing_group_relaxations(ctx, [item])
        assert not error and metadata[0]["original_min_count"] == 2
        group.min_count = 0
        item.min_count = 0
        assert validate_staffing_group_relaxations(ctx, [item])[2]
        assert diagnostics._staffing_group_summary(ctx) == ([], [], [])
        assert not any(row["code"] == code for row in _staffing(ctx))


def test_group_relaxation_diagnostic_prioritizes_larger_single_day_group(monkeypatch) -> None:
    high = FakeGroup("rule-high", "4人グループ", date(2026, 7, 20), 4, ("day",))
    low = FakeGroup("rule-low", "3人グループ", date(2026, 7, 19), 3, ("day",))
    context = FakeContext(
        staffing_groups=[low, high],
        shifts_by_id={"day": SimpleNamespace(symbol="日")},
    )

    def fake_solve(probe_context, **_kwargs):
        assert len(probe_context.staffing_groups) == 2
        if all(group.min_count == 0 for group in probe_context.staffing_groups):
            return SimpleNamespace(status=SolverStatus.SUCCESS, assignments={}, extra_early=set())
        counts = {
            (group.rule_id, group.target_date): group.min_count
            for group in probe_context.staffing_groups
        }
        if counts[(high.rule_id, high.target_date)] == 3:
            return SimpleNamespace(status=SolverStatus.SUCCESS, assignments={}, extra_early=set())
        return SimpleNamespace(status=SolverStatus.INFEASIBLE)

    monkeypatch.setattr(diagnostics, "solve_context", fake_solve)
    monkeypatch.setattr(diagnostics, "validate_assignment_map", lambda *_: ([], []))

    _issues, _recommendations, _timed_out, candidates = diagnostics._group_relaxation_diagnostic(
        context,
        started=time.monotonic(),
        limit_seconds=30,
    )

    assert candidates == [
        {
            "rule_id": "rule-high",
            "group_name": "4人グループ",
            "target_date": "2026-07-20",
            "current_min_count": 4,
            "min_count": 3,
            "member_shifts": ["日"],
            "message": "2026-07-20の勤務グループ「4人グループ」は4→3に下げると生成できる可能性があります。",
        }
    ]


def test_explicit_request_diagnostic_returns_verified_date_window(monkeypatch) -> None:
    dates = [date(2026, 9, day) for day in range(16, 24)]
    employee = SimpleNamespace(id="employee", name="職員A")
    shift = SimpleNamespace(id="day", symbol="日")
    requests = {
        (employee.id, target_date): SimpleNamespace(
            request_type=RequestType.SHIFT,
            shift_type_id=shift.id,
            source="UI",
        )
        for target_date in dates
    }
    context = FakeRequestContext(
        dates=dates,
        requests=requests,
        employees=[employee],
        shifts_by_id={shift.id: shift},
    )

    def fake_probe(probe_context, **_kwargs):
        remaining_dates = {key[1] for key in probe_context.requests}
        return not remaining_dates or dates[0] not in remaining_dates

    monkeypatch.setattr(diagnostics, "_run_probe", fake_probe)

    issues, recommendations, checked, timed_out = (
        diagnostics._explicit_request_conflict_diagnostic(
            context,
            started=time.monotonic(),
            limit_seconds=30,
        )
    )

    assert not timed_out
    assert issues[0]["code"] == "EXPLICIT_REQUEST_COMBINATION_CONFLICT"
    assert issues[0]["category"] == "強い候補"
    assert [item["target_date"] for item in issues[0]["request_conflicts"]] == [
        "2026-09-16",
    ]
    assert "2026-09-16〜2026-09-16" in issues[0]["message"]
    assert recommendations
    assert any(item["type"] == "EXPLICIT_REQUEST_WINDOW" for item in checked)
    assert context.requests == requests


def test_explicit_request_diagnostic_reduces_same_day_candidates(monkeypatch) -> None:
    target_date = date(2026, 9, 22)
    employees = [
        SimpleNamespace(id=employee_id, name=f"職員{employee_id}")
        for employee_id in ("A", "B", "C")
    ]
    shift = SimpleNamespace(id="day", symbol="日")
    requests = {
        (employee.id, target_date): SimpleNamespace(
            request_type=RequestType.SHIFT,
            shift_type_id=shift.id,
            source="UI",
        )
        for employee in employees
    }
    context = FakeRequestContext(
        dates=[target_date],
        requests=requests,
        employees=employees,
        shifts_by_id={shift.id: shift},
    )

    def fake_probe(probe_context, **_kwargs):
        return ("C", target_date) not in probe_context.requests

    monkeypatch.setattr(diagnostics, "_run_probe", fake_probe)

    issues, _recommendations, checked, _timed_out = (
        diagnostics._explicit_request_conflict_diagnostic(
            context,
            started=time.monotonic(),
            limit_seconds=30,
        )
    )

    assert [item["employee_id"] for item in issues[0]["request_conflicts"]] == ["C"]
    assert any(item["type"] == "EXPLICIT_REQUEST_REDUCTION" for item in checked)
    assert context.requests == requests


def test_verified_request_repairs_returns_only_solver_verified_change(monkeypatch) -> None:
    target_date = date(2026, 9, 22)
    employee = SimpleNamespace(id="employee", name="職員A")
    day = SimpleNamespace(
        id="day",
        symbol="日",
        category="DAY",
        floor="NONE",
        display_order=1,
    )
    late = SimpleNamespace(
        id="late",
        symbol="遅",
        category="LATE",
        floor="NONE",
        display_order=2,
    )
    request = SimpleNamespace(
        request_type=RequestType.SHIFT,
        shift_type_id=day.id,
        source="UI",
    )
    context = SimpleNamespace(
        dates=[target_date],
        requests={(employee.id, target_date): request},
        employees=[employee],
        shifts=[day, late],
        shifts_by_id={day.id: day, late.id: late},
    )
    monkeypatch.setattr(
        diagnostics,
        "_candidate_shifts",
        lambda *_args, **_kwargs: [None, day.id, late.id],
    )

    def fake_solve(_context, **kwargs):
        override = kwargs.get("request_overrides", {})
        status = (
            SolverStatus.SUCCESS
            if override.get((employee.id, target_date)) == late.id
            else SolverStatus.INFEASIBLE
        )
        return SimpleNamespace(status=status)

    monkeypatch.setattr(diagnostics, "solve_context", fake_solve)

    def fake_changed(context, changes):
        return SimpleNamespace(overrides=changes), []
    monkeypatch.setattr(diagnostics, "changed_context", fake_changed)
    monkeypatch.setattr(diagnostics, "validate_assignment_map", lambda *_args: ([], []))
    original_solve = fake_solve
    monkeypatch.setattr(diagnostics, "solve_context", lambda trial, **kw: SimpleNamespace(
        status=original_solve(trial, request_overrides=trial.overrides).status,
        assignments={}, extra_early=set(),
    ))

    repairs, stats, timed_out = diagnostics._verified_request_repairs(
        context,
        started=time.monotonic(),
        limit_seconds=30,
    )

    assert not timed_out
    assert len(repairs) == 1
    assert repairs[0]["verified"] is True
    assert repairs[0]["changes"][0]["from"] == "日"
    assert repairs[0]["changes"][0]["to"] == "遅"
    assert "生成可能です" in repairs[0]["message"]
    assert stats["requests_considered"] == 1
    assert stats["single_probes"] == 2


def test_verified_request_repairs_finds_two_request_combination(monkeypatch) -> None:
    target_date = date(2026, 9, 22)
    employees = [
        SimpleNamespace(id="A", name="職員A"),
        SimpleNamespace(id="B", name="職員B"),
    ]
    day = SimpleNamespace(
        id="day",
        symbol="日",
        category="DAY",
        floor="NONE",
        display_order=1,
    )
    requests = {
        (employee.id, target_date): SimpleNamespace(
            request_type=RequestType.SHIFT,
            shift_type_id=day.id,
            source="UI",
        )
        for employee in employees
    }
    context = SimpleNamespace(
        dates=[target_date],
        requests=requests,
        employees=employees,
        shifts=[day],
        shifts_by_id={day.id: day},
    )
    monkeypatch.setattr(
        diagnostics,
        "_candidate_shifts",
        lambda *_args, **_kwargs: [None, day.id],
    )

    def fake_solve(_context, **kwargs):
        override = kwargs.get("request_overrides", {})
        status = (
            SolverStatus.SUCCESS
            if override == {
                ("A", target_date): None,
                ("B", target_date): None,
            }
            else SolverStatus.INFEASIBLE
        )
        return SimpleNamespace(status=status)

    monkeypatch.setattr(diagnostics, "solve_context", fake_solve)

    monkeypatch.setattr(diagnostics, "changed_context", lambda context, changes: (SimpleNamespace(overrides=changes), []))
    monkeypatch.setattr(diagnostics, "validate_assignment_map", lambda *_args: ([], []))
    original_solve = fake_solve
    monkeypatch.setattr(diagnostics, "solve_context", lambda trial, **kw: SimpleNamespace(
        status=original_solve(trial, request_overrides=trial.overrides).status,
        assignments={}, extra_early=set(),
    ))

    repairs, stats, timed_out = diagnostics._verified_request_repairs(
        context,
        started=time.monotonic(),
        limit_seconds=30,
    )

    assert not timed_out
    assert len(repairs) == 1
    assert len(repairs[0]["changes"]) == 2
    assert repairs[0]["message"] == "この2件を変更すると生成可能です。"
    assert stats["single_probes"] == 2
    assert stats["combination_probes"] == 1
