from sqlalchemy import select

from shift_planner.db import get_session
from shift_planner.models import (
    Employee,
    ExternalNightLeader,
    PeriodEmployeeSetting,
    ScheduleVersion,
)
from shift_planner.schemas import EditVersionPayload
from shift_planner.services.solver import generate_schedule
from shift_planner.services.versions import create_edited_version


def test_version_conditions(app, simple_period):
    with app.app_context():
        session = get_session()
        version_id = generate_schedule(simple_period, time_limit_seconds=20)["version"]["id"]
        client = app.test_client()

        def read():
            response = client.get(f"/api/versions/{version_id}")
            assert response.status_code == 200
            return response.get_json()

        assert read()["condition_changes"] == []
        employee = session.scalar(select(Employee))
        employee.display_order += 100
        session.commit()
        assert read()["condition_changes"] == []
        setting = session.scalar(select(PeriodEmployeeSetting))
        original = setting.holiday_target_units
        setting.holiday_target_units += 2
        session.commit()
        result = read()
        assert result["current_rule_errors"]
        (change,) = result["condition_changes"]
        assert change["before"] == str(original)
        assert change["after"] == str(original + 2)
        assert "公休" in change["label"]
        edited = create_edited_version(version_id, EditVersionPayload(edits=[]))
        child = client.get(f"/api/versions/{edited['version']['id']}").get_json()
        assert child["condition_changes"] == [change]
        session.get(ScheduleVersion, version_id).condition_snapshot = None
        session.commit()
        legacy = read()
        assert legacy["condition_changes"] is None
        assert legacy["current_rule_errors"]


def test_external_leader_added_and_removed(app, simple_period):
    with app.app_context():
        session = get_session()
        version_id = generate_schedule(simple_period, time_limit_seconds=20)["version"]["id"]
        version = session.get(ScheduleVersion, version_id)
        leader = ExternalNightLeader(period_id=simple_period, target_date=version.period.start_date)
        session.add(leader)
        session.commit()
        client = app.test_client()
        url = f"/api/versions/{version_id}"
        changes = client.get(url).get_json()["condition_changes"]
        assert any(
            c["label"].startswith("外部リーダー") and c["before"] == "登録なし" for c in changes
        )
        session.delete(leader)
        session.commit()
        assert client.get(url).get_json()["condition_changes"] == []
