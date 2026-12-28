import hashlib
import json
import zipfile
from dataclasses import replace

import pytest

import standalone_launcher as launcher
from shift_planner.routes import maintenance
from shift_planner.services import nas_sync
from shift_planner.services.backup import create_backup_zip


def test_unpack_rechecks_whole_archive(tmp_path):
    package = tmp_path / "test.zip"
    with zipfile.ZipFile(package, "w") as z:
        z.writestr(launcher.EXE, b"app")
        z.writestr("_internal/test.dll", b"dll")
    dest = tmp_path / "new"
    dest.mkdir()
    launcher.unpack(package, hashlib.sha256(package.read_bytes()).hexdigest(), dest)
    assert (dest / launcher.EXE).read_bytes() == b"app"


def test_retention_preview_and_stale_revision(client, app):
    url = "/api/maintenance/retention"
    settings = client.get(url).get_json()
    assert settings["monthly"] == 24 and settings["pulls"] == 10
    with app.app_context():
        manual = create_backup_zip(reason="manual")
        for _ in range(3):
            create_backup_zip(reason="application-exit")
    settings.update(latest=1, daily=1, monthly=1)
    preview = client.put(url, json=settings).get_json()
    assert preview["delete_count"] == 2 and not preview["saved"]
    saved = client.put(url, json=preview).get_json()
    assert saved["saved"] and saved["deleted_count"] == 2 and manual.exists()
    assert client.put(url, json=preview).status_code == 409
    assert client.get(url).get_json()["latest"] == 1


def test_shared_retention_and_interruption(app, client, tmp_path):
    root = tmp_path / "nas"
    root.mkdir()
    app.config["APP_CONFIG"] = replace(app.config["APP_CONFIG"], nas_root=root)
    url = "/api/maintenance/retention"
    shared = client.get(url + "?scope=shared").get_json()
    shared["history_days"] = 80
    preview = client.put(url, json=shared).get_json()
    assert client.put(url, json=preview).get_json()["saved"]
    assert client.get(url).get_json()["history_days"] == 90
    folder = root / "ShiftPlannerData"
    guard = folder / nas_sync.GUARD_NAME
    guard.mkdir()
    with app.app_context():
        assert nas_sync.push_workspace()["busy"]
        (guard / "owner.json").write_text(json.dumps(
            {"protocol": 2, "stage": "start", "owner": "ab" * 16}))
        assert nas_sync.push_workspace()["success"]
        with nas_sync._sync_guard(folder, "test"):
            assert nas_sync.push_workspace()["busy"]
        assert not guard.exists()


def test_update_requires_clean_tabs_and_ready_build(app, client, monkeypatch):
    app.config.update(LAUNCH_PROBE="local", LAUNCH_READY=True)
    monkeypatch.setattr(maintenance.updates, "get_update_status", lambda _: {
        "version": "1.1.1", "status": "awaiting_approval", "package_sha256": "abc"})
    url = "/api/maintenance/update"
    body = {"action": "exit", "version": "1.1.1", "dirty": False}
    tab = {"tab_id": "a" * 32, "dirty": True, "busy": False}
    client.post("/api/browser/heartbeat", json=tab)
    assert client.post(url, json=body).status_code == 409
    tab["dirty"] = False
    client.post("/api/browser/heartbeat", json=tab)
    assert client.post(url, json={**body, "version": "1.1.0"}).status_code == 409
    assert client.post(url, json=body).status_code == 200
    assert client.get("/api/maintenance/status").get_json()["update"]["state"] == "scheduled"
    assert client.post(url, json={"action": "later"}).status_code == 200
    assert app.extensions["maintenance"].approved is None


def test_report_filters_untrusted_details(client, tmp_path):
    (tmp_path / "maintenance-events.jsonl").write_text(
        '[1,"sync",500]\n[2,"secret",400]\n[3,"api","secret"]\n')
    report = client.get("/api/maintenance/report").get_json()
    assert report["events"] == [[1, "sync", 500]]
    assert "secret" not in str(report) and str(tmp_path) not in str(report)


@pytest.mark.parametrize("changed", [False, True])
def test_interrupted_switch(tmp_path, changed):
    supervisor = launcher.Supervisor(tmp_path, tmp_path)
    supervisor.updates.mkdir()
    supervisor.db.parent.mkdir()
    supervisor.db.write_bytes(b"before")
    work = tmp_path / ".shift-update-test"
    (work / "old/_internal").mkdir(parents=True)
    (work / "old" / launcher.EXE).write_bytes(b"original")
    launcher.write(supervisor.journal, work=work.name, data=str(tmp_path), version="1.1.1",
                   before=launcher.fingerprint(supervisor.db), phase="switch")
    if changed:
        supervisor.db.write_bytes(b"new")
        with pytest.raises(launcher.Failure, match="HOLD"):
            supervisor.recover()
        assert supervisor.db.read_bytes() == b"new" and work.exists()
    else:
        supervisor.recover()
        assert (supervisor.app / launcher.EXE).read_bytes() == b"original"
        assert not work.exists()
