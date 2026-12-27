from sqlalchemy import select

from shift_planner.models import Employee
from shift_planner.services import employee_review as review


def test_changed_warnings():
    original = dict(severity="warning", code="night", target_date="2026-10-20", shortage=1)
    worse = dict(original, shortage=2)
    moved = dict(original, target_date="2026-10-21")
    notice = dict(original, severity="notice")
    assert review.changed_warnings([original], [original, moved, notice]) == [moved]
    assert review.changed_warnings([notice], [original]) == [original]
    assert review.changed_warnings([original], [worse]) == [worse]
    assert not review.changed_warnings([worse], [original])


def test_warning_retry_and_rollback(client, monkeypatch):
    def check(session, period_id):
        return [dict(code="test", severity="warning", employee_id=e.id, message="確認")
                for e in session.scalars(select(Employee)) if e.name == "TestA"]

    monkeypatch.setattr(review, "employee_checks", check)
    url = "/api/employees/batch"
    items = [dict(name="Test" + key, client_id="new:" + key,
                  employment_type="FULL_TIME", primary_floor="3F") for key in "AB"]
    payload = dict(items=items)
    first = client.put(url, json=payload)
    assert first.status_code == 409
    assert first.json["warnings"][0]["employee_id"] == "new:A"
    payload["confirmed_warning_token"] = first.json["warning_token"]
    items[1]["name"] = "Other"
    retry = client.put(url, json=payload)
    assert retry.status_code == 409
    payload["confirmed_warning_token"] = retry.json["warning_token"]
    result = client.put(url, json=payload)
    assert result.status_code == 200
    assert sorted(e["name"] for e in result.json["items"]) == ["Other", "TestA"]
    assert client.put(url, json={"items": result.json["items"]}).status_code == 200
