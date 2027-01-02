from sqlalchemy.exc import IntegrityError

from shift_planner.services import master_batch


def test_employee_details_atomic_retry_and_omission(client, monkeypatch):
    url = "/api/employees/batch"
    rows = [
        dict(name=f"テスト{i}", employment_type="FULL_TIME", primary_floor="3F", client_id=f"new:{i}")
        for i in range(5)
    ]
    initial = client.put(url, json={"items": rows[:4]}).get_json()["items"]
    for row, existing in zip(rows, initial, strict=False):
        row["id"] = existing["id"]
        del row["client_id"]
        row["name"] += "変更"
    for row in rows:
        row["restrictions"] = {"category_bans": ["NIGHT"]}
        row["defaults"] = {
            "items": [{"weekday": 2, "request_type": "OFF"}],
            "nth_items": [{"nth": 1, "weekday": 3, "request_type": "PAID_LEAVE"}],
        }
    rows[-1]["restrictions"]["shift_bans"] = ["missing"]
    failed = client.put(url, json={"items": rows})
    assert failed.status_code == 400
    assert failed.get_json()["details"][0]["target_id"] == "new:4"
    assert client.get("/api/employees").get_json() == initial
    del rows[-1]["restrictions"]["shift_bans"]

    original = master_batch.prepare_defaults

    def fail_after_insert(session, payload):
        write = original(session, payload)

        def fail(employee_id):
            write(employee_id)
            session.flush()
            raise IntegrityError("test", {}, Exception())

        return fail

    with monkeypatch.context() as patch:
        patch.setattr(master_batch, "prepare_defaults", fail_after_insert)
        assert client.put(url, json={"items": rows}).status_code >= 400
    assert client.get("/api/employees").get_json() == initial
    first = f"/api/employees/{initial[0]['id']}"
    assert not client.get(first + "/restrictions").get_json()["category_bans"]
    assert not client.get(first + "/part-weekly-defaults").get_json()["items"]

    saved = client.put(url, json={"items": rows}).get_json()
    assert saved["created"][0]["client_id"] == "new:4"
    assert saved["created"][0]["id"] == saved["items"][-1]["id"]
    assert [item["name"] for item in client.get("/api/employees").get_json()] == [
        row["name"] for row in rows
    ]
    for item in saved["items"]:
        path = f"/api/employees/{item['id']}"
        assert client.get(path + "/restrictions").get_json()["category_bans"] == ["NIGHT"]
        defaults = client.get(path + "/part-weekly-defaults").get_json()
        assert defaults["items"][0]["request_type"] == "OFF"
        assert defaults["nth_items"][0]["request_type"] == "PAID_LEAVE"
    del rows[0]["defaults"], rows[0]["restrictions"]
    assert client.put(url, json={"items": rows[:1]}).status_code == 200
    assert client.get(first + "/restrictions").get_json()["category_bans"] == ["NIGHT"]
    assert client.get(first + "/part-weekly-defaults").get_json() == defaults


def test_add_employee_with_existing_period(client, simple_period, app):
    from shift_planner.db import get_session
    from shift_planner.models import PeriodEmployeeSetting

    row = dict(name="追加職員", employment_type="FULL_TIME", primary_floor="3F", client_id="new:1")
    response = client.put("/api/employees/batch", json={"items": [row]})
    assert response.status_code == 200, response.get_json()
    employee_id = response.get_json()["created"][0]["id"]
    with app.app_context():
        assert get_session().query(PeriodEmployeeSetting).filter_by(
            period_id=simple_period, employee_id=employee_id
        ).count() == 1


def test_visibility_not_a_scheduling_condition(app, client, simple_period):
    from shift_planner.db import get_session
    from shift_planner.services.scheduling_context import load_context
    from shift_planner.services.solver import solve_context
    from shift_planner.services.validator import validate_assignment_map

    def context():
        return load_context(get_session(), simple_period)

    with app.app_context():
        before = context()
        fingerprint = before.input_fingerprint
        snapshot = before.condition_snapshot
    url = "/api/employees"
    employees = client.get(url).json
    assert all(not e["hidden_from_list"] for e in employees)
    first = employees[0]
    row = {k: v for k, v in first.items() if k != "code"}
    row["hidden_from_list"] = True
    response = client.put(url + "/batch", json={"items": [row]})
    assert response.status_code == 200, response.json
    assert client.get(url).json == [dict(first, hidden_from_list=True), *employees[1:]]
    with app.app_context():
        after = context()
        assert after.input_fingerprint == fingerprint
        assert after.condition_snapshot == snapshot
        result = solve_context(after, phase=1, time_limit_seconds=10, optimize=False)
        assert any(eid == first["id"] for eid, day in result.assignments)
        assert not validate_assignment_map(after, result.assignments)[0]
    del row["hidden_from_list"]
    assert client.put(url + "/batch", json={"items": [row]}).json["items"][0]["hidden_from_list"]
    row["hidden_from_list"] = False
    assert client.put(url + "/batch", json={"items": [row]}).json["items"] == employees
