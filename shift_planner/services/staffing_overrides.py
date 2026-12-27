"""固定勤務による必要人数の例外。探索範囲を限定するための仮固定は含めない。"""

from collections import defaultdict
from datetime import date

from shift_planner.domain import EmploymentType, RequestType
from shift_planner.services.scheduling_context import SchedulingContext, nth_weekday_in_month


def fixed_staffing(context: SchedulingContext) -> dict[tuple[date, str], dict[str, str]]:
    shifts = context.shifts_by_id
    rows = defaultdict(dict)
    for employee in context.employees:
        if employee.excluded_from_staffing_count:
            continue
        eid = employee.id
        for day in context.dates:
            key = eid, day
            if not employee.is_available(day):
                continue
            request = context.requests.get(key)
            if key in context.manual_fixed_assignments and key in context.fixed_assignments:
                sid = context.fixed_assignments[key]
                source = "手動固定"
            elif request is not None:
                if request.request_type != RequestType.SHIFT:
                    continue
                sid = request.shift_type_id
                if request.source in {"PART_DEFAULT", "WEEKLY_DEFAULT"}:
                    nth = nth_weekday_in_month(day)
                    source = (f"第{nth}曜日既定"
                              if (eid, nth, day.weekday()) in context.part_nth_weekday_defaults
                              else "曜日既定")
                elif request.source in {"UI", "EXCEL"}:
                    source = "勤務希望" if request.source == "UI" else "勤務希望（Excel）"
                else:
                    continue
            elif employee.employment_type == EmploymentType.PART_TIME and key not in context.part_default_suppressions:
                pattern = context.part_patterns.get((eid, day.weekday()))
                if not pattern:
                    continue
                sid = pattern.shift_type_id
                source = "曜日既定"
            else:
                continue
            if key in context.fixed_assignments and context.fixed_assignments[key] != sid:
                continue
            shift = shifts.get(sid)
            if shift and shift.is_night_leader and day in context.external_leaders:
                continue
            if shift and (credit := shift.credited_shift_id()):
                rows[day, credit][eid] = source
    return dict(rows)


def staffing_warnings(context: SchedulingContext) -> list[dict]:
    from shift_planner.services.solver import staffing_count_bounds

    fixed = fixed_staffing(context)
    if not fixed:
        return []
    names = {e.id: e.name for e in context.employees}
    shifts = context.shifts_by_id
    bounds = staffing_count_bounds(context, include_fixed=False)
    warnings = []
    for (day, sid), staff in sorted(fixed.items()):
        required, exact = bounds.get((day, sid), (0, False))
        if not exact or len(staff) <= required:
            continue
        employees = [dict(employee_id=eid, employee_name=names[eid], source=source)
                     for eid, source in staff.items()]
        members = "、".join(f"{names[eid]}（{source}）" for eid, source in staff.items())
        excess = len(staff) - required
        symbol = shifts[sid].symbol
        warnings.append(dict(
            code="FIXED_STAFFING_EXCESS", severity="WARNING", target_date=day.isoformat(),
            shift_type_id=sid, shift_symbol=symbol, required_count=required,
            fixed_count=len(staff), excess_count=excess, employees=employees,
            message=f"{day} {symbol}：必要{required}名／固定{len(staff)}名（{excess}名超過）。"
                    f"固定勤務を優先し、自動追加はありません。{members}",
        ))
    return warnings


def schedule_warnings(context: SchedulingContext) -> list[dict]:
    return [
        dict(code=row["code"], severity=row["severity"], message=row["message"],
             target_date=date.fromisoformat(row["target_date"]), details=row)
        for row in staffing_warnings(context)
    ]
