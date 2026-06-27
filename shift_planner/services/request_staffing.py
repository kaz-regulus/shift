from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any

from shift_planner.domain import RequestType


def request_only_staffing_minimums(context: Any) -> dict[tuple[date, str], int]:
    minimums: dict[tuple[date, str], int] = defaultdict(int)
    employees_by_id = {employee.id: employee for employee in context.employees}
    for (employee_id, target_date), request in context.requests.items():
        employee = employees_by_id.get(employee_id)
        if employee and employee.excluded_from_staffing_count:
            continue
        if (
            request.request_type != RequestType.SHIFT
            or not request.shift_type_id
            or request.source == "PART_DEFAULT"
        ):
            continue
        shift = context.shifts_by_id.get(request.shift_type_id)
        if not shift or not shift.request_only:
            continue
        credited_shift_id = shift.credited_shift_id()
        if not credited_shift_id:
            continue
        minimums[(target_date, credited_shift_id)] += 1
    return dict(minimums)
