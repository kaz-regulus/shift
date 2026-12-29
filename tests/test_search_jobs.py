import time

from shift_planner.db import get_session
from shift_planner.models import ScheduleVersion
from shift_planner.services.generation_jobs import get_generation_job
from shift_planner.services.validator import validate_version


def wait_for(client, path, ready):
    for _ in range(500):
        data = client.get(path).get_json()
        if ready(data):
            return data
        time.sleep(0.02)
    raise AssertionError(data)


def test_preview_and_adoption(app, client, simple_period):
    key = client.post(f"/api/periods/{simple_period}/generate-jobs").get_json()["job_id"]
    path = f"/api/generation-jobs/{key}"
    result = wait_for(client, path, lambda d: d["status"] in {"failed", "succeeded"})
    assert result["status"] == "succeeded", result.get("errors")
    job = get_generation_job(key)
    assert job.control.preview["version"]["id"] == result["version"]["id"]
    with app.app_context():
        assert get_session().query(ScheduleVersion).count() == 1
        assert not validate_version(result["version"]["id"])
    if not job.control.improvement:
        from shift_planner.services.solver import SolveResult
        from shift_planner.domain import SolverStatus
        from shift_planner.models import Assignment
        with app.app_context():
            cells = get_session().query(Assignment).filter_by(version_id=result["version"]["id"])
            assignments = {(a.employee_id, a.target_date): a.shift_type_id for a in cells}
        job.control.improvement = SolveResult(SolverStatus.SUCCESS, assignments=assignments)
    body = {"version_id": result["version"]["id"]}
    assert client.post(path + "/adopt", json={"version_id":"stale"}).status_code == 409
    saved = client.post(path + "/adopt", json=body)
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["version"]["id"] != body["version_id"]
    assert client.post(path + "/adopt", json=body).status_code == 409


def test_async_diagnosis(app, client, simple_period):
    key = client.post(f"/api/periods/{simple_period}/diagnostic-jobs").get_json()["job_id"]
    path = f"/api/diagnostic-jobs/{key}"
    result = wait_for(client, path, lambda d: d.get("done"))
    assert result.get("status") == "FEASIBLE", result
    assert result["adjustments_preview_only"]
    assert client.delete(path).status_code == 200
    assert client.get(path).status_code == 404
    with app.app_context():
        assert get_session().query(ScheduleVersion).count() == 0


def test_stopping_generation_blocks_adoption(client, simple_period):
    key = client.post(f"/api/periods/{simple_period}/generate-jobs").get_json()["job_id"]
    path = f"/api/generation-jobs/{key}"
    assert client.post(path + "/stop").status_code == 200
    state = wait_for(client, path, lambda d: d["status"] in {"failed", "succeeded"})
    assert not state["improvement_available"]
    assert client.post(path + "/adopt", json={"version_id":"old"}).status_code == 409


def test_diagnostic_progress_before_completion(client, simple_period, monkeypatch):
    from threading import Event
    from shift_planner.services import diagnostics
    from shift_planner.services.search_control import publish_repair
    ready, resume = Event(), Event()

    def simulate(*args, **kwargs):
        publish_repair({"verified": True, "changes": []})
        ready.set()
        resume.wait(4)
        publish_repair({"verified": True, "changes": []})
        return {}

    monkeypatch.setattr(diagnostics, "diagnose_infeasible", simulate)
    key = client.post(f"/api/periods/{simple_period}/diagnostic-jobs").get_json()["job_id"]
    path = f"/api/diagnostic-jobs/{key}"
    try:
        assert ready.wait(3)
        state = client.get(path).get_json()
        assert len(state["repair_options"]) == 1 and not state.get("done")
        assert client.delete(path).status_code == 200
    finally:
        resume.set()
    assert client.get(path).status_code == 404


def test_diagnostic_findings_accumulate_before_repair_search_finishes(client, simple_period, monkeypatch):
    from threading import Event

    from shift_planner.services import diagnostics

    entered, advance, checking, finish = (Event() for _ in range(4))
    original = diagnostics.precheck_context

    def precheck(context):
        result = original(context)
        result["issues"].append({"code": "TEST", "message": "事前検証の結果"})
        result["warnings"].append({"message": "注意事項"})
        return result

    def night_check(*args):
        entered.set()
        assert advance.wait(10)
        return {"type": "NIGHT_LIMIT_CHECK", "message": "試算結果"}

    def repairs(*args, **kwargs):
        checking.set()
        assert finish.wait(10)
        return [], {}, False

    monkeypatch.setattr(diagnostics, "precheck_context", precheck)
    monkeypatch.setattr(diagnostics, "_night_limit_check", night_check)
    monkeypatch.setattr(diagnostics, "_verified_request_repairs", repairs)
    key = client.post(f"/api/periods/{simple_period}/diagnostic-jobs").get_json()["job_id"]
    path = f"/api/diagnostic-jobs/{key}"
    try:
        assert entered.wait(8)
        first = client.get(path).get_json()
        assert not first.get("done")
        assert first["diagnostic_issues"][0]["message"] == "事前検証の結果"
        assert first["warnings"][-1]["message"] == "注意事項"
        advance.set()
        assert checking.wait(8)
        second = client.get(path).get_json()
        assert not second.get("done")
        assert second["diagnostic_issues"] == first["diagnostic_issues"]
        assert second["checked_constraints"][-1]["message"] == "試算結果"
        finish.set()
        final = wait_for(client, path, lambda data: data.get("done"))
        assert final["checked_constraints"] == second["checked_constraints"]
        assert final["diagnostic_issues"] == first["diagnostic_issues"]
    finally:
        advance.set()
        finish.set()
        client.delete(path)
