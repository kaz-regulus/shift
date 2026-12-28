from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from flask import Flask

from shift_planner.db import get_session
from shift_planner.domain import SolverStatus
from shift_planner.services.auto_sync import schedule_auto_sync
from shift_planner.services.precheck import (
    adjust_period_holiday_targets_to_fixed_requests,
    adjust_period_paid_leave_targets_to_fixed_requests,
    precheck_context,
    suggestions_from_precheck,
)
from shift_planner.services.scheduling_context import load_context
from shift_planner.services.solver import generate_schedule
from shift_planner.services.search_control import SearchControl, SearchStopped, active_search

RUNNING_STATUSES = {"queued", "running"}
MAX_RETAINED_COMPLETED_JOBS = 50
PHASE_PROGRESS: dict[int, tuple[int, int]] = {
    1: (5, 20),
    2: (20, 35),
    3: (35, 50),
    4: (50, 70),
    5: (70, 90),
}


@dataclass
class GenerationJob:
    id: str
    period_id: str
    max_seconds: int
    status: str = "queued"
    message: str = "生成待機中"
    current_phase: int | None = None
    created_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    updated_at: float = field(default_factory=time.monotonic)
    stage_started_at: float | None = None
    stage_budget_seconds: float | None = None
    progress_base: float = 0
    progress_target: float = 0
    result: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    existing: bool = False
    control: SearchControl = field(default_factory=SearchControl)
    guard: threading.Lock = field(default_factory=threading.Lock)
    staffing_group_relaxations: dict[tuple[str, Any], int] = field(default_factory=dict)
    staffing_group_relaxation_items: list[dict[str, Any]] = field(default_factory=list)

    def current_progress(self) -> int:
        if self.status == "succeeded":
            return 100
        if self.status == "failed":
            return int(max(0, min(100, round(self.progress_base))))
        if not self.stage_started_at or not self.stage_budget_seconds:
            return int(max(0, min(99, round(self.progress_base))))
        elapsed = max(0.0, time.monotonic() - self.stage_started_at)
        ratio = min(1.0, elapsed / max(1.0, self.stage_budget_seconds))
        progress = self.progress_base + (self.progress_target - self.progress_base) * ratio
        return int(max(0, min(99, round(progress))))

    def elapsed_seconds(self) -> int:
        if not self.started_at:
            return 0
        return int(max(0, time.monotonic() - self.started_at))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.id,
            "period_id": self.period_id,
            "status": self.status,
            "progress_percent": self.current_progress(),
            "current_phase": self.current_phase,
            "message": self.message,
            "elapsed_seconds": self.elapsed_seconds(),
            "max_seconds": self.max_seconds,
        }
        if self.control.preview.get("version"):
            payload["version"] = self.control.preview["version"]
        if self.result:
            payload.update({key: value for key, value in self.result.items() if key != "status"})
            payload["solver_status"] = self.result.get("status")
        if self.errors:
            payload["errors"] = self.errors
        if self.existing:
            payload["existing"] = True
        if self.control.stopped.is_set():
            payload["improvement_available"] = False
        return payload


_jobs: dict[str, GenerationJob] = {}
_jobs_lock = threading.Lock()


def generation_running() -> bool:
    with _jobs_lock:
        return any(job.status in RUNNING_STATUSES for job in _jobs.values())


def _prune_completed_jobs_locked() -> None:
    completed = sorted(
        (job for job in _jobs.values() if job.status not in RUNNING_STATUSES),
        key=lambda job: job.updated_at,
        reverse=True,
    )
    for stale_job in completed[MAX_RETAINED_COMPLETED_JOBS:]:
        _jobs.pop(stale_job.id, None)


def _set_stage(
    job: GenerationJob,
    *,
    message: str,
    base: float,
    target: float,
    budget: float,
    phase: int | None = None,
) -> None:
    with _jobs_lock:
        job.status = "running"
        job.message = message
        job.current_phase = phase
        job.stage_started_at = time.monotonic()
        job.stage_budget_seconds = max(1.0, budget)
        job.progress_base = max(0, min(99, base))
        job.progress_target = max(job.progress_base, min(99, target))
        job.updated_at = time.monotonic()


def _finish_success(job: GenerationJob, result: dict[str, Any]) -> None:
    with _jobs_lock:
        job.status = "succeeded"
        job.message = "生成が完了しました"
        job.progress_base = 100
        job.progress_target = 100
        job.stage_started_at = None
        job.stage_budget_seconds = None
        job.result = result
        job.errors = []
        job.updated_at = time.monotonic()
        _prune_completed_jobs_locked()


def _finish_failed(job: GenerationJob, result: dict[str, Any]) -> None:
    with _jobs_lock:
        progress = job.current_progress()
        job.status = "failed"
        job.message = str(result.get("message") or "生成に失敗しました")
        job.progress_base = progress
        job.progress_target = job.progress_base
        job.stage_started_at = None
        job.stage_budget_seconds = None
        job.result = result
        errors = result.get("errors")
        job.errors = [str(item) for item in errors] if isinstance(errors, list) else []
        job.updated_at = time.monotonic()
        _prune_completed_jobs_locked()


def _format_holiday_adjustment_message(adjustments: list[dict[str, Any]]) -> str:
    if not adjustments:
        return ""
    if len(adjustments) == 1:
        item = adjustments[0]
        return f"{item['employee_name']}の職員別公休を{item['to_days']:g}日に補正しました。"
    return f"{len(adjustments)}名の職員別公休を固定公休数に合わせて補正しました。"


def _format_paid_leave_adjustment_message(adjustments: list[dict[str, Any]]) -> str:
    if not adjustments:
        return ""
    if len(adjustments) == 1:
        item = adjustments[0]
        return f"{item['employee_name']}の職員別有休を{item['to_days']:g}日に補正しました。"
    return f"{len(adjustments)}名の職員別有休を希望数に合わせて補正しました。"


def _mark_local_changes() -> None:
    return None


def _run_generation_job(app: Flask, job_id: str) -> None:
    with _jobs_lock:
        job = _jobs[job_id]
        job.status = "running"
        job.started_at = time.monotonic()
        job.updated_at = job.started_at

    def progress_callback(event: dict[str, Any]) -> None:
        phase = event.get("phase")
        if isinstance(phase, int) and phase in PHASE_PROGRESS:
            base, target = PHASE_PROGRESS[phase]
            optimize = bool(event.get("optimize", True))
            message = (
                f"第{phase}段階 実行可能解を探索中"
                if not optimize
                else f"第{phase}段階を探索中"
            )
            _set_stage(
                job,
                message=message,
                base=base,
                target=target,
                budget=float(event.get("time_budget_seconds") or 1),
                phase=phase,
            )
        elif event.get("event") == "saving":
            _set_stage(
                job,
                message="生成結果を保存・検証中",
                base=90,
                target=99,
                budget=float(event.get("time_budget_seconds") or 5),
            )

    with app.app_context():
        try:
            _set_stage(job, message="事前検証中", base=0, target=5, budget=3)
            session = get_session()
            holiday_adjustments = adjust_period_holiday_targets_to_fixed_requests(
                session,
                job.period_id,
            )
            paid_leave_adjustments = adjust_period_paid_leave_targets_to_fixed_requests(
                session,
                job.period_id,
            )
            session.commit()
            if holiday_adjustments or paid_leave_adjustments:
                _mark_local_changes()
                schedule_auto_sync(app, reason="generation-adjustments")
            context = load_context(
                session,
                job.period_id,
                staffing_group_relaxations=job.staffing_group_relaxations,
            )
            precheck_result = precheck_context(context)
            precheck = {
                **precheck_result,
                "suggestions": suggestions_from_precheck(precheck_result["issues"]),
            }
            if precheck["issues"]:
                _finish_failed(
                    job,
                    {
                        "status": SolverStatus.ERROR.value,
                        "message": "\n".join(
                            str(issue.get("message", "")) for issue in precheck["issues"]
                        ),
                        "precheck_issues": precheck["issues"],
                        "warnings": precheck["warnings"],
                        "constraint_issues": precheck["constraint_issues"],
                        "ban_overrides": precheck["ban_overrides"],
                        "suggestions": precheck["suggestions"],
                        "holiday_adjustments": holiday_adjustments,
                        "holiday_adjustment_message": _format_holiday_adjustment_message(
                            holiday_adjustments
                        ),
                        "paid_leave_adjustments": paid_leave_adjustments,
                        "paid_leave_adjustment_message": _format_paid_leave_adjustment_message(
                            paid_leave_adjustments
                        ),
                    },
                )
                return

            # CP-SAT may invoke this on a native worker thread. Use its own session.
            def first_solution(fingerprint, solution):
                with job.guard, app.app_context():
                    job.control.check()
                    saving = time.monotonic()
                    reason = "自動生成（勤務グループ一時緩和）" if job.staffing_group_relaxation_items else "自動生成（初回成立版）"
                    version = _save_candidate(job, fingerprint, solution, reason)
                    job.control.initial = solution.assignments
                    job.control.preview = {"version": version, "objective": solution.objective,
                                           "fingerprint": fingerprint,
                                           "save_seconds": round(time.monotonic() - saving, 3)}

            job.control.first_solution = first_solution
            token = active_search.set(job.control)
            result = generate_schedule(
                job.period_id,
                time_limit_seconds=job.max_seconds,
                solver_worker_count=app.config["APP_CONFIG"].solver_worker_count,
                progress_callback=progress_callback,
                staffing_group_relaxations=job.staffing_group_relaxations,
                relaxations=job.staffing_group_relaxation_items,
                reason=(
                    "自動生成（勤務グループ一時緩和）"
                    if job.staffing_group_relaxation_items
                    else "自動生成"
                ),
            )
            if job.staffing_group_relaxation_items:
                result["staffing_group_relaxations"] = job.staffing_group_relaxation_items
            result["holiday_adjustments"] = holiday_adjustments
            result["holiday_adjustment_message"] = _format_holiday_adjustment_message(
                holiday_adjustments
            )
            result["paid_leave_adjustments"] = paid_leave_adjustments
            result["paid_leave_adjustment_message"] = _format_paid_leave_adjustment_message(
                paid_leave_adjustments
            )
            result["warnings"] = [*precheck["warnings"], *result.get("warnings", [])]
            result["ban_overrides"] = precheck["ban_overrides"]
            result["constraint_issues"] = [
                *precheck["constraint_issues"],
                *result.get("constraint_issues", []),
            ]
            if result.get("version"):
                _mark_local_changes()
                schedule_auto_sync(app, reason="generation-job")
                _finish_success(job, result)
            else:
                errors = result.get("errors")
                if not result.get("message"):
                    result["message"] = (
                        "\n".join(str(item) for item in errors)
                        if isinstance(errors, list) and errors
                        else "条件を満たす勤務表を生成できませんでした。生成不能診断を実行してください。"
                    )
                _finish_failed(job, result)
        except SearchStopped:
            _finish_failed(job, {"status": "CANCELLED", "message": "探索を停止しました。"})
        except Exception as error:
            _finish_failed(
                job,
                {
                    "status": SolverStatus.ERROR.value,
                    "message": "生成ジョブでエラーが発生しました。",
                    "errors": [f"{type(error).__name__}: {error}"],
                },
            )


        finally:
            if "token" in locals():
                active_search.reset(token)
            job.control.first_solution = None
            job.control.initial = {}


def _save_candidate(job, fingerprint, solution, reason, base_id=None):
    from sqlalchemy import select, text
    from shift_planner.models import ScheduleVersion
    from shift_planner.services.solver import _save_result

    session = get_session()
    session.execute(text("BEGIN IMMEDIATE"))
    context = load_context(session, job.period_id, staffing_group_relaxations=job.staffing_group_relaxations)
    latest = session.scalar(select(ScheduleVersion.id).where(
        ScheduleVersion.period_id == job.period_id
    ).order_by(ScheduleVersion.version_number.desc()).limit(1))
    if context.input_fingerprint != fingerprint or (base_id and base_id != latest):
        raise ValueError("設定または保存版が変わったため、再生成してください。")
    job.control.check()
    return _save_result(context, solution, reason, relaxations=job.staffing_group_relaxation_items).to_dict()


def adopt_improvement(job, base_id):
    with job.guard:
        control = job.control
        if (job.status != "succeeded" or control.stopped.is_set() or not control.improvement
                or not base_id or base_id != control.preview["version"]["id"]):
            raise ValueError("採用可能な改善案がありません。")
        version = _save_candidate(job, control.preview["fingerprint"], control.improvement,
                                  "自動生成（改善版）", base_id)
        control.improvement = None
        job.result["improvement_available"] = False
        return version


def start_generation_job(
    app: Flask,
    period_id: str,
    *,
    max_seconds: int,
    staffing_group_relaxations: dict[tuple[str, Any], int] | None = None,
    staffing_group_relaxation_items: list[dict[str, Any]] | None = None,
) -> GenerationJob:
    with _jobs_lock:
        for job in _jobs.values():
            if (job.period_id == period_id and job.status in RUNNING_STATUSES
                    and not job.control.stopped.is_set()):
                job.existing = True
                return job
        job = GenerationJob(
            id=str(uuid4()),
            period_id=period_id,
            max_seconds=max_seconds,
            staffing_group_relaxations=staffing_group_relaxations or {},
            staffing_group_relaxation_items=staffing_group_relaxation_items or [],
        )
        _jobs[job.id] = job
    thread = threading.Thread(
        target=_run_generation_job,
        args=(app, job.id),
        daemon=True,
        name=f"generation-job-{job.id}",
    )
    thread.start()
    return job


def get_generation_job(job_id: str) -> GenerationJob | None:
    with _jobs_lock:
        return _jobs.get(job_id)


def clear_generation_jobs_for_tests() -> None:
    with _jobs_lock:
        _jobs.clear()
