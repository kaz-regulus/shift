import pytest
from pydantic import ValidationError

from shift_planner.db import dispose_database, get_session, initialize_database
from shift_planner.models import Employee
from shift_planner.schemas import EmployeeBatchPayload, EmployeePayload
from shift_planner.services.master_batch import apply_employee_batch

BASE = {"name": "Test", "employment_type": "FULL_TIME", "primary_floor": "3F"}
MEMORY = {
    "night_min": 3,
    "night_target": 4,
    "night_max": 5,
    "can_be_night_leader": True,
    "extra_early_max": 7,
    "can_cross_floor_support": True,
}


@pytest.mark.parametrize("memory", [
    {"night_min": True}, {"night_max": "5"}, {"night_max": 32},
    {"night_min": 4, "night_target": 3}, {"extra_early_max": -1},
    {"can_be_night_leader": 1}, {"can_cross_floor_support": "false"}, {"unknown": False},
])
def test_invalid_memory(memory):
    with pytest.raises(ValidationError):
        EmployeePayload.model_validate({**BASE, "remembered_settings": memory})


def save(session, **fields):
    payload = EmployeeBatchPayload.model_validate({"items": [{**BASE, **fields}]})
    return apply_employee_batch(session, payload)["items"][0]


def test_restart_and_preview(app):
    with app.app_context():
        row = save(get_session(), remembered_settings=MEMORY)
        assert row["night_min"] == row["night_target"] == row["night_max"] == 0
        assert not row["can_be_night_leader"] and not row["can_cross_floor_support"]
        assert not row["can_extra_early"] and row["extra_early_max"] == 1
        dispose_database()
        initialize_database(app.config["APP_CONFIG"])
        session = get_session()
        assert save(session, id=row["id"])["remembered_settings"] == MEMORY
        payload = EmployeeBatchPayload.model_validate({
            "items": [{**BASE, "id": row["id"], "remembered_settings": {}}],
            "period_id": "test", "confirmed_warning_token": "test",
        })
        result = apply_employee_batch(session, payload, commit=False)
        assert result["items"][0]["remembered_settings"] == {}
        session.rollback()
        assert session.get(Employee, row["id"]).remembered_settings == MEMORY


def test_nas_restore(app, client, tmp_path):
    root = tmp_path / "nas"
    root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(root)}).status_code == 200
    with app.app_context():
        row = save(get_session(), remembered_settings=MEMORY)
    push = client.post("/api/sync/push", json={"expected_remote_snapshot_id": None})
    assert push.status_code == 200, push.json
    snapshot = client.get("/api/sync/status").json["remote_snapshot_id"]
    with app.app_context():
        assert save(get_session(), id=row["id"], remembered_settings={})["remembered_settings"] == {}
    pull = client.post("/api/sync/pull", json={"expected_remote_snapshot_id": snapshot, "force": True})
    assert pull.status_code == 200, pull.json
    with app.app_context():
        assert get_session().get(Employee, row["id"]).remembered_settings == MEMORY
