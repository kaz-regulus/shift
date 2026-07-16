from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace

from shift_planner.domain import SolverStatus
from shift_planner.services import diagnostics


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


def test_group_relaxation_diagnostic_prioritizes_larger_single_day_group(monkeypatch) -> None:
    high = FakeGroup("rule-high", "4人グループ", date(2026, 7, 20), 4, ("day",))
    low = FakeGroup("rule-low", "3人グループ", date(2026, 7, 19), 3, ("day",))
    context = FakeContext(
        staffing_groups=[low, high],
        shifts_by_id={"day": SimpleNamespace(symbol="日")},
    )

    def fake_solve(probe_context, *, time_limit_seconds):
        if not probe_context.staffing_groups:
            return SimpleNamespace(status=SolverStatus.SUCCESS)
        counts = {
            (group.rule_id, group.target_date): group.min_count
            for group in probe_context.staffing_groups
        }
        if counts[(high.rule_id, high.target_date)] == 3:
            return SimpleNamespace(status=SolverStatus.SUCCESS)
        return SimpleNamespace(status=SolverStatus.INFEASIBLE)

    monkeypatch.setattr(diagnostics, "solve_with_relief_stages", fake_solve)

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
