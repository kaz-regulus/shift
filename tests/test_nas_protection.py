import time
from dataclasses import replace

import pytest

from shift_planner import create_app
from shift_planner.db import dispose_database, get_session, initialize_database
from shift_planner.models import Employee
from shift_planner.services import backup, nas_sync


@pytest.fixture
def share(client, tmp_path, simple_period):
    root = tmp_path / "nas"
    root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(root)}).status_code == 200
    assert client.get("/api/sync/status").json["local_changed"] is None
    result = client.post("/api/sync/push", json={"expected_remote_snapshot_id": None})
    assert result.json["local_changed"] is False
    return root / "ShiftPlannerData" / "current.zip"


def edit(name):
    session = get_session()
    session.query(Employee).filter_by(code="E01").one().name = name
    session.commit()


def test_job_commit_is_detected(client, share, simple_period, monkeypatch):
    from shift_planner.services import generation_jobs

    def generate(period_id, **kwargs):
        edit("job")
        return {"status": "SUCCESS", "version": {"id": "generated"}}

    monkeypatch.setattr(generation_jobs, "generate_schedule", generate)
    job = client.post(f"/api/periods/{simple_period}/generate-jobs").json
    for _ in range(100):
        job = client.get(f"/api/generation-jobs/{job['job_id']}").json
        if job["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert job["status"] == "succeeded", job
    assert client.get("/api/sync/status").json["local_changed"] is True


@pytest.mark.parametrize("action", ["push", "pull"])
def test_invalid_or_absent_snapshot(client, share, action):
    path = f"/api/sync/{action}"
    assert client.post(path, data="{", content_type="application/json").status_code == 400
    body = {"expected_remote_snapshot_id": None, "force": True}
    assert client.post(path, json=body).status_code == 409


def test_two_pcs(app, client, share, tmp_path):
    first = app.config["APP_CONFIG"]
    expected = client.get("/api/sync/status").json["remote_snapshot_id"]
    edit("A")
    assert client.get("/api/sync/status").json["local_changed"] is True
    second = tmp_path / "second"
    dispose_database()
    other = create_app(replace(
        first, data_dir=second, instance_dir=second / "instance",
        database_path=second / "instance" / "local.db",
        backup_dir=second / "backups", sync_work_dir=second / "work",
    )).test_client()
    body = {"expected_remote_snapshot_id": expected}
    assert other.post("/api/sync/pull", json=body).json["local_changed"] is False
    edit("B")
    assert other.post("/api/sync/push", json=body).status_code == 200
    saved = share.read_bytes()
    dispose_database()
    initialize_database(first)
    status = client.get("/api/sync/status").json
    assert status["local_changed"] and status["remote_changed"]
    for action in ("push", "pull"):
        result = client.post(f"/api/sync/{action}", json={**body, "force": True})
        assert result.status_code == 409
        assert result.json["remote_changed"]
    assert share.read_bytes() == saved
    assert get_session().query(Employee).filter_by(code="E01").one().name == "A"


@pytest.mark.parametrize("action", ["push", "pull"])
def test_backup_failure(client, share, monkeypatch, action):
    edit("local")
    saved = share.read_bytes()

    def fail(**kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(nas_sync if action == "push" else backup, "create_backup_zip", fail)
    assert client.post(f"/api/sync/{action}").status_code == 409
    assert share.read_bytes() == saved
    assert client.get("/api/sync/status").json["local_changed"] is True
    assert get_session().query(Employee).filter_by(code="E01").one().name == "local"


@pytest.mark.parametrize("action", ["push", "pull"])
def test_remote_changes_during_transfer(client, share, monkeypatch, action):
    copy = nas_sync.safe_copy2

    def race(source, target):
        copy(source, target)
        share.write_bytes(b"new remote")

    monkeypatch.setattr(nas_sync, "safe_copy2", race)
    edit("local")
    result = client.post(f"/api/sync/{action}", json={"force": True})
    assert result.status_code == 409
    assert result.json["remote_changed"]
    assert share.read_bytes() == b"new remote"
    assert client.get("/api/sync/status").json["local_changed"] is True
