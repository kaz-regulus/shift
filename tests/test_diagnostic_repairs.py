from dataclasses import replace
from types import SimpleNamespace
import time

from shift_planner.db import get_session
from shift_planner.domain import EmploymentType, Floor, RequestType, SolverStatus
from shift_planner.models import Employee, ShiftType, ShiftRequest, SchedulePeriod, PeriodEmployeeSetting
from shift_planner.services.scheduling_context import load_context
from shift_planner.services.diagnostic_repairs import changed_context, probe_repairs, PAID_REQUEST
from shift_planner.services.precheck import precheck_context


def test_excess_and_paid_repair_are_verified_without_mutation(app, client, simple_period):
    with app.app_context():
        session = get_session()
        period = session.get(SchedulePeriod, simple_period)
        period.end_date = period.start_date
        employees = session.query(Employee).order_by(Employee.code).all()
        third = Employee(code="E03", name="職員C", employment_type=EmploymentType.FULL_TIME,
                         primary_floor=Floor.FLOOR_3, night_min=0, night_target=0, night_max=0)
        session.add(third)
        session.flush()
        session.add(PeriodEmployeeSetting(period_id=period.id, employee_id=third.id,
                                         holiday_target_units=0, paid_leave_target_units=0))
        for setting in session.query(PeriodEmployeeSetting).all():
            setting.holiday_target_units = 0
        day = session.query(ShiftType).filter_by(code="3_DAY").one()
        for employee in employees:
            session.add(ShiftRequest(period_id=period.id, employee_id=employee.id,
                                     target_date=period.start_date, request_type=RequestType.SHIFT,
                                     shift_type_id=day.id, source="UI"))
        session.add(ShiftRequest(period_id=period.id, employee_id=third.id,
                                 target_date=period.start_date, request_type=RequestType.OFF, source="UI"))
        session.commit()
        context = load_context(session, period.id)
        issues = [w for w in precheck_context(context)["warnings"] if w["code"] == "FIXED_STAFFING_EXCESS"]
        assert len(issues) == 1
        assert issues[0]["severity"] == "WARNING"
        assert issues[0]["fixed_count"] == 2
        assert issues[0]["required_count"] == 1
        assert len(issues[0]["employees"]) == 2
        repairs, stats, _ = probe_repairs(context, started=time.monotonic(), limit=20)
        assert repairs
        assert [change["employee_id"] for change in repairs[0]["changes"]] == [third.id]
        assert all(option["validation_errors"] == [] for option in repairs)
        assert repairs[0]["paid_leave_adjustments"][0]["to_units"] == 2
        assert stats["single_probes"] == 1
        assert context.settings[third.id].paid_leave_target_units == 0
        assert context.requests[(third.id, period.start_date)].request_type == RequestType.OFF
        assert not session.dirty
        before = "\n".join(session.connection().connection.driver_connection.iterdump())
        response = client.post(f"/api/periods/{period.id}/diagnose")
        assert response.status_code == 200
        payload = response.get_json()
        assert any(w["code"] == "FIXED_STAFFING_EXCESS" for w in payload["warnings"])
        assert all(i["code"] != "FIXED_STAFFING_EXCESS" for i in payload["diagnostic_issues"])
        after = "\n".join(session.connection().connection.driver_connection.iterdump())
        assert before == after
        employees[0].excluded_from_staffing_count = True
        assert all(w["code"] != "FIXED_STAFFING_EXCESS" for w in precheck_context(context)["warnings"])


def test_fixed_excess_alone_needs_no_repair(app, client, simple_period):
    with app.app_context():
        session = get_session()
        period = session.get(SchedulePeriod, simple_period)
        period.end_date = period.start_date
        day = session.query(ShiftType).filter_by(code="3_DAY").one()
        for setting in session.query(PeriodEmployeeSetting).all():
            setting.holiday_target_units = 0
            session.add(ShiftRequest(
                period_id=period.id, employee_id=setting.employee_id, target_date=period.start_date,
                request_type=RequestType.SHIFT, shift_type_id=day.id, source="EXCEL",
            ))
        session.commit()
        payload = client.post(f"/api/periods/{period.id}/diagnose").get_json()
        assert payload["status"] == "FEASIBLE"
        assert payload["diagnostic_issues"] == []
        assert payload["repair_options"] == []
        assert any(w["code"] == "FIXED_STAFFING_EXCESS" for w in payload["warnings"])


def test_paid_preview_never_lowers_existing_target(app, simple_period):
    with app.app_context():
        session = get_session()
        context = load_context(session, simple_period)
        employee = context.employees[0]
        key = employee.id, context.dates[0]
        request = ShiftRequest(employee_id=employee.id, target_date=key[1],
                               request_type=RequestType.OFF, source="EXCEL")
        context = replace(context, requests={key: request})
        context.settings[employee.id].paid_leave_target_units = 4
        trial, adjustments = changed_context(context, {key: PAID_REQUEST})
        assert trial.requests[key].request_type == RequestType.PAID_LEAVE
        assert trial.settings[employee.id].paid_leave_target_units == 4
        assert adjustments == []
        assert context.requests[key].request_type == RequestType.OFF


def test_repair_rejected_when_independent_validation_fails(app, simple_period, monkeypatch):
    from shift_planner.services import diagnostic_repairs

    with app.app_context():
        context = load_context(get_session(), simple_period)
        key = context.employees[0].id, context.dates[0]
        context = replace(context, requests={key: ShiftRequest(
            employee_id=key[0], target_date=key[1], request_type=RequestType.OFF, source="UI",
        )})
        monkeypatch.setattr(diagnostic_repairs, "solve_context", lambda *_args, **_kw: SimpleNamespace(
            status=SolverStatus.SUCCESS, assignments={}, extra_early=set(),
        ))
        monkeypatch.setattr(diagnostic_repairs, "validate_assignment_map", lambda *_args: (["検証エラー"], []))
        repairs, stats, _ = probe_repairs(context, started=time.monotonic(), limit=20)
        assert repairs == []
        assert stats["single_probes"] == 1
        repairs, stats, timed_out = probe_repairs(context, started=time.monotonic()-30, limit=20)
        assert repairs == [] and timed_out
        assert stats["single_probes"] == 0


def test_removing_request_restores_weekday_default(app, simple_period):
    with app.app_context():
        context = load_context(get_session(), simple_period)
        key = context.employees[0].id, context.dates[0]
        default = SimpleNamespace(request_type=RequestType.OFF, shift_type_id=None)
        request = ShiftRequest(employee_id=key[0], target_date=key[1], request_type=RequestType.PAID_LEAVE, source="UI")
        context = replace(context, requests={key: request},
                          part_weekly_defaults={(key[0], key[1].weekday()): default})
        trial, _ = changed_context(context, {key: None})
        assert trial.requests[key].source == "PART_DEFAULT"
        assert trial.requests[key].request_type == RequestType.OFF
        assert context.requests[key].request_type == RequestType.PAID_LEAVE
