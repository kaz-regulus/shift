"""実行: python -m pytest -s tests/benchmark_solver.py"""

import cProfile
from dataclasses import replace
import pstats
from statistics import median
from time import perf_counter
import tracemalloc

from shift_planner.db import get_session
from shift_planner.domain import SolverStatus
from shift_planner.services.diagnostics import diagnose_infeasible
from shift_planner.services.scheduling_context import load_context
from shift_planner.services.solver import solve_context
from shift_planner.services.validator import validate_assignment_map


def measure(name, run):
    times = []
    values = []
    for _ in range(5):
        start = perf_counter()
        values.append(run())
        times.append((perf_counter() - start) * 1000)
    # 計測器による時間の上振れを避け、メモリとプロファイルは別試行にする。
    tracemalloc.start()
    try:
        run()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    print(f"{name}: median={median(times):.2f}ms max={max(times):.2f}ms "
          f"Python peak={peak / 1024:.1f}KiB results={values}")
    profile = cProfile.Profile()
    profile.runcall(run)
    pstats.Stats(profile).strip_dirs().sort_stats("cumulative").print_stats(16)


def test_benchmark(app, simple_period):
    with app.app_context():
        ctx = load_context(get_session(), simple_period)
        key = ctx.dates[0], ctx.shifts_by_code["3_DAY"].id
        impossible = replace(ctx, staffing_exceptions={key: 3})

        def generate():
            result = solve_context(ctx, phase=5, time_limit_seconds=20, solver_worker_count=1)
            assert result.status == SolverStatus.SUCCESS
            errors, _ = validate_assignment_map(ctx, result.assignments, result.extra_early)
            assert not errors
            return result.objective

        def diagnose():
            result = diagnose_infeasible(simple_period, snapshot=impossible, time_limit_seconds=20)
            assert result["status"] == "DIAGNOSED" and not result["timed_out"]
            return result["diagnostic_issues"][0]["code"]

        measure("generate", generate)
        measure("diagnose", diagnose)
