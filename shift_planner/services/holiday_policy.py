from __future__ import annotations

from shift_planner.domain import EmploymentType
from shift_planner.models import Employee


def enforces_holiday_target(employee: Employee) -> bool:
    """Whether generated public-holiday units must exactly match the employee target."""
    return (
        employee.employment_type != EmploymentType.PART_TIME
        and not employee.ignore_holiday_target
    )
