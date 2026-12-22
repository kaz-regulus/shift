from __future__ import annotations

import argparse
import json
import tempfile
import time
from datetime import date
from pathlib import Path

from shift_planner import create_app
from shift_planner.config import AppConfig
from shift_planner.db import dispose_database, get_session
from shift_planner.domain import EmploymentType, Floor, PeriodStatus, RuleScope
from shift_planner.logging_setup import close_configured_logging
from shift_planner.models import (
    Employee,
    PeriodEmployeeSetting,
    SchedulePeriod,
    ShiftType,
    StaffingGroupRule,
    StaffingGroupRuleMember,
)
from shift_planner.services.seed import ensure_default_shift_types
from shift_planner.services.solver import generate_schedule
from shift_planner.services.validator import validate_version


def run_benchmark(time_limit_seconds: int, *, workers=0, background=False) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="shift-planner-benchmark-") as temp_name:
        root = Path(temp_name)
        config = AppConfig(
            data_dir=root,
            instance_dir=root / "instance",
            database_path=root / "instance" / "shift_planner.db",
            backup_dir=root / "backups",
            sync_work_dir=root / "sync-work",
            nas_root=None,
            solver_time_limit_seconds=time_limit_seconds,
            solver_worker_count=workers,
            diagnostic_time_limit_seconds=time_limit_seconds,
        )
        app = create_app(config)
        with app.app_context():
            ensure_default_shift_types()
            session = get_session()
            shifts = {
                item.code: item
                for item in session.query(ShiftType)
                .filter(
                    ShiftType.code.in_(
                        ["3_EARLY", "3_DAY", "3_LATE", "4_EARLY", "4_DAY", "4_LATE"]
                    )
                )
                .all()
            }
            employees: list[Employee] = []
            for floor_index, floor in enumerate((Floor.FLOOR_3, Floor.FLOOR_4), start=3):
                for index in range(12):
                    employee = Employee(
                        code=f"F{floor_index}-{index + 1:02d}",
                        name=f"匿名{floor_index}階{index + 1:02d}",
                        employment_type=EmploymentType.FULL_TIME,
                        primary_floor=floor,
                        night_min=0,
                        night_target=0,
                        night_max=0,
                    )
                    session.add(employee)
                    employees.append(employee)
            session.flush()
            period = SchedulePeriod(
                start_date=date(2026, 7, 16),
                end_date=date(2026, 8, 15),
                status=PeriodStatus.DRAFT,
                default_max_consecutive_days=5,
            )
            session.add(period)
            session.flush()
            for index, employee in enumerate(employees):
                # Each floor needs 124 rest days: 4 employees x 11 + 8 x 10.
                rest_days = 11 if index % 12 < 4 else 10
                session.add(
                    PeriodEmployeeSetting(
                        period_id=period.id,
                        employee_id=employee.id,
                        holiday_target_units=rest_days * 2,
                        paid_leave_target_units=0,
                    )
                )
            for floor in ("3", "4"):
                for suffix, required in (("EARLY", 2), ("DAY", 4), ("LATE", 2)):
                    shift = shifts[f"{floor}_{suffix}"]
                    session.add(
                        StaffingGroupRule(
                            name=f"{floor}階{suffix}",
                            members=[StaffingGroupRuleMember(shift_type_id=shift.id)],
                            scope=RuleScope.STANDARD,
                            min_count=required,
                        )
                    )
            session.commit()
            from shift_planner.services.scheduling_context import load_context
            groups = load_context(session, period.id).staffing_groups
            if len(groups) != 6 * 31 or sum(g.min_count for g in groups) != 16 * 31:
                raise RuntimeError("測定用勤務グループの人数設定が不正です")

            started = time.monotonic()
            first = None
            if background:
                from shift_planner.services.generation_jobs import start_generation_job
                job = start_generation_job(app, period.id, max_seconds=time_limit_seconds)
                while job.status in {"queued", "running"}:
                    if job.control.preview and first is None:
                        first = time.monotonic() - started
                    if time.monotonic() - started > time_limit_seconds + 10:
                        job.control.stop()
                        raise TimeoutError("生成ジョブが終了しません")
                    time.sleep(0.02)
                result = job.result or {}
                if job.status == "failed":
                    raise RuntimeError(job.errors)
                first = first or time.monotonic() - started
            else:
                result = generate_schedule(
                    period.id, time_limit_seconds=time_limit_seconds, solver_worker_count=workers,
                )
            elapsed = time.monotonic() - started
            version = result.get("version")
            validation_errors = validate_version(version["id"]) if version else []
            payload: dict[str, object] = {
                "employees": len(employees),
                "days": 31,
                "staffing_slots_per_day": 16,
                "status": result.get("status"),
                "phase": result.get("phase"),
                "elapsed_seconds": round(elapsed, 3),
                "validation_errors": validation_errors,
                "performance": result.get("performance"),
                "first_saved_seconds": round(first, 3) if first else None,
                "improvement_available": result.get("improvement_available", False),
            }
        dispose_database()
        close_configured_logging()
        return payload


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=300)
    parser.add_argument("--workers", type=int, default=0)
    parser.add_argument("--background", action="store_true")
    args = parser.parse_args()
    result = run_benchmark(args.limit, workers=args.workers, background=args.background)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] not in {"SUCCESS", "FEASIBLE_TIMEOUT"}:
        raise SystemExit(1)
    if result["validation_errors"]:
        raise SystemExit(1)
    if float(result["elapsed_seconds"]) > args.limit:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
