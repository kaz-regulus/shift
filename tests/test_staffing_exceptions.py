from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from shift_planner import create_app
from shift_planner.db import dispose_database, get_session
from shift_planner.domain import RequestType, RuleScope
from shift_planner.models import (
    Employee, SchedulePeriod, ShiftRequest, ShiftType, StaffingException,
    StaffingGroupRule, StaffingGroupRuleMember,
)
from shift_planner.services.solver import generate_schedule
from shift_planner.services.validator import validate_version


@pytest.fixture
def setup_rows(app, simple_period):
    with app.app_context():
        session = get_session()
        shift = session.scalar(select(ShiftType).where(ShiftType.code == "3_DAY"))
        group = StaffingGroupRule(
            name="日勤", scope=RuleScope.WEEKDAY, weekday=3, min_count=1,
            members=[StaffingGroupRuleMember(shift_type_id=shift.id)],
        )
        session.add(group)
        session.commit()
        return (
            f"/api/periods/{simple_period}/staffing-exceptions",
            dict(target_date="2026-07-16", shift_type_id=shift.id, group_rule_id=None, count=2),
            dict(target_date="2026-07-16", shift_type_id=None, group_rule_id=group.id, count=None),
        )


def save(client, url, items):
    revision = client.get(url).json["revision"]
    response = client.put(url, json=dict(revision=revision, items=items))
    assert response.status_code == 200, response.json
    return response.json


def test_group_exception_does_not_silently_disappear(app, client, setup_rows, simple_period):
    url, _, group = setup_rows
    save(client, url, [group])
    with app.app_context():
        session = get_session()
        session.get(StaffingGroupRule, group["group_rule_id"]).weekday = 0
        session.commit()
        result = generate_schedule(simple_period, time_limit_seconds=5)
        assert any("対象曜日外" in msg and group["target_date"] in msg for msg in result["errors"])
    save(client, url, [])


def test_atomic_save_and_choices(client, setup_rows):
    url, shift, group = setup_rows
    initial = client.get(url).json
    choices = initial["choices"]
    option = next(s for s in choices["shifts"] if s["id"] == shift["shift_type_id"])
    row = get_session().get(ShiftType, option["id"])
    assert row.symbol in option["label"] and row.name in option["label"]
    assert option["normal"] == "1名"
    assert all(s["normal"] in {"自動", "1名"} for s in choices["shifts"])
    dates = next(g["dates"] for g in choices["groups"] if g["id"] == group["group_rule_id"])
    assert "2026-07-16" in dates and "2026-07-17" not in dates
    last = dict(shift, target_date="2026-08-15", count=9999)
    saved = save(client, url, [last, shift, group])
    assert saved["items"] == [group, shift, last]
    assert client.put(url, json={"items": []}).status_code == 400
    assert client.put(url, json=initial).status_code == 409
    for bad in [
        shift, dict(shift, target_date="2026-08-16"), dict(shift, shift_type_id=None),
        dict(shift, group_rule_id=group["group_rule_id"]), dict(group, target_date="2026-07-17"),
        dict(shift, shift_type_id="unknown"), dict(shift, disabled=True),
        *(dict(shift, count=value) for value in [0, -1, 1.5, True, "2", 10000, 2**63]),
    ]:
        valid = shift if bad == shift else last
        response = client.put(url, json=dict(revision=saved["revision"], items=[valid, bad]))
        assert response.status_code == 400, bad
        assert client.get(url).json["items"] == saved["items"]
    response = client.put("/api/staffing-group-rules/batch", json={
        "items": [], "delete_ids": [group["group_rule_id"]],
    })
    assert response.status_code == 400 and "2026-07-16" in str(response.json)
    assert save(client, url, [])["items"] == []


def test_credited_choices_and_master_changes(client, setup_rows):
    url, shift, group = setup_rows
    session = get_session()
    target = session.get(ShiftType, shift["shift_type_id"])
    alias = ShiftType(code="ALIAS", name="別勤務", symbol="別", category=target.category,
                      staffing_credit_shift_id=target.id)
    session.add(alias)
    session.commit()
    choices = client.get(url).json["choices"]["shifts"]
    assert not any(item["id"] == alias.id for item in choices)
    assert "別勤務" in next(item["label"] for item in choices if item["id"] == target.id)
    saved = save(client, url, [shift, group])
    session = get_session()
    session.get(StaffingGroupRule, group["group_rule_id"]).weekday = 4
    session.get(ShiftType, shift["shift_type_id"]).active = False
    session.commit()
    assert client.put(url, json=saved).status_code == 409
    current = client.get(url).json
    assert current["items"] == saved["items"]
    for item in [shift, group]:
        response = client.put(url, json=dict(items=[item], revision=current["revision"]))
        assert response.status_code == 400 and "再設定" in response.json["error"]
    assert save(client, url, [])["items"] == []


def test_period_cascade(client, simple_period, setup_rows):
    url, shift, group = setup_rows
    session = get_session()
    period = SchedulePeriod(start_date=date(2026, 8, 16), end_date=date(2026, 9, 15))
    session.add(period)
    session.commit()
    other = f"/api/periods/{period.id}/staffing-exceptions"
    save(client, url, [shift, group])
    assert client.get(other).json["items"] == []
    saved = save(client, other, [dict(shift, target_date="2026-08-16")])
    response = client.delete(f"/api/periods/{simple_period}", json={"confirmation": "2026-07"})
    assert response.status_code == 200, response.json
    assert client.get(url).status_code == 404
    assert client.get(other).json["items"] == saved["items"]
    assert get_session().query(StaffingException).count() == 1


def test_database_constraints(client, simple_period, setup_rows):
    url, shift, group = setup_rows
    save(client, url, [shift, group])
    for item in [shift, group, dict(shift, shift_type_id=None),
                 dict(group, shift_type_id=shift["shift_type_id"]),
                 dict(shift, count=0, target_date="2026-07-17"),
                 dict(shift, count=10000, target_date="2026-07-17")]:
        session = get_session()
        session.add(StaffingException(period_id=simple_period, **dict(
            item, target_date=date.fromisoformat(item["target_date"])
        )))
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()


def test_zip_round_trip(app, client, tmp_path, simple_period, setup_rows):
    url, shift, group = setup_rows
    root = tmp_path / "nas"
    root.mkdir()
    assert client.put("/api/sync/settings", json={"nas_root": str(root)}).status_code == 200
    save(client, url, [dict(shift, count=1), dict(shift, target_date="2026-07-17", count=None), group])
    expected = client.get(url).json
    with app.app_context():
        session = get_session()
        for employee_id in session.scalars(select(Employee.id)):
            session.add(ShiftRequest(
                period_id=simple_period, employee_id=employee_id, target_date=date(2026, 7, 16),
                request_type=RequestType.SHIFT, shift_type_id=shift["shift_type_id"],
            ))
        session.commit()
        result = generate_schedule(simple_period, time_limit_seconds=20)
        assert "version" in result, result
        version_id = result["version"]["id"]
        assert validate_version(version_id) == []
    path = f"/api/versions/{version_id}"
    version = client.get(path).json
    assert any(w["code"] == "FIXED_STAFFING_EXCESS" for w in version["warnings"])
    pushed = client.post("/api/sync/push", json={"expected_remote_snapshot_id": None})
    assert pushed.status_code == 200, pushed.json
    second = tmp_path / "second"
    dispose_database()
    app2 = create_app(replace(
        app.config["APP_CONFIG"], data_dir=second, instance_dir=second / "instance",
        database_path=second / "instance" / "local.db",
        backup_dir=second / "backups", sync_work_dir=second / "work",
    ))
    other = app2.test_client()
    pulled = other.post("/api/sync/pull", json={
        "expected_remote_snapshot_id": pushed.json["remote_snapshot_id"],
    })
    assert pulled.status_code == 200, pulled.json
    assert other.get(url).json == expected
    assert other.get(path).json == version
    with app2.app_context():
        assert validate_version(version_id) == []


def test_zero_group_keeps_floor_and_disabled_removes_it(app, client, simple_period, setup_rows):
    from shift_planner.services.scheduling_context import load_context
    from shift_planner.services.solver import solve_context
    from shift_planner.services.validator import validate_assignment_map

    url, shift, group = setup_rows
    sid = shift["shift_type_id"]
    gid = group["group_rule_id"]
    with app.app_context():
        session = get_session()
        session.get(StaffingGroupRule, gid).allowed_floors = {sid: ["3F", "COMMON"]}
        session.commit()
    items = [dict(group, count=0), dict(group, target_date="2026-07-23"),
             dict(group, target_date="2026-07-30", count=1)]
    assert save(client, url, items)["items"] == items
    assert client.get(url).json["items"] == items
    with app.app_context():
        ctx = load_context(get_session(), simple_period)
        days = [date(2026, 7, d) for d in (16, 23, 30)]
        mins = {g.target_date: g.min_count for g in ctx.staffing_groups if g.rule_id == gid}
        assert [mins[d] for d in days] == [0, 0, 1]
        assert [(d, sid) in ctx.group_floors for d in days] == [True, False, True]
        result = solve_context(ctx, phase=1, time_limit_seconds=10, optimize=False)
        assert result.assignments, result.message
        assert validate_assignment_map(ctx, result.assignments)[0] == []
    save(client, url, [])
    with app.app_context():
        ctx = load_context(get_session(), simple_period)
        assert all(g.min_count == 1 for g in ctx.staffing_groups if g.rule_id == gid)


def test_group_zero_upgrade_preserves_existing_rows(app, client, setup_rows):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from shift_planner.db import get_engine

    url, shift, group = setup_rows
    save(client, url, [group, shift])
    with app.app_context():
        config = Config()
        config.set_main_option("script_location", str(Path(app.root_path) / "migrations"))
        with get_engine().begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0022_group_floors")
            command.upgrade(config, "head")
            assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    assert client.get(url).json["items"] == [group, shift]
    zero = dict(group, count=0)
    assert save(client, url, [zero, shift])["items"] == [zero, shift]
