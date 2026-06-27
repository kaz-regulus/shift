from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from shift_planner.models import Employee, PeriodEmployeeSetting, SchedulePeriod


def ensure_period_employee_settings(
    session: Session,
    period_id: str,
) -> list[dict[str, Any]]:
    """Create missing per-period employee settings for active employees.

    Existing periods can miss these rows when an employee was inactive during period
    creation and later re-enabled. Generation requires one setting row per active,
    period-overlapping employee.
    """
    period = session.get(SchedulePeriod, period_id)
    if not period:
        return []
    existing_employee_ids = {
        item.employee_id
        for item in session.scalars(
            select(PeriodEmployeeSetting).where(
                PeriodEmployeeSetting.period_id == period_id
            )
        ).all()
    }
    employees = session.scalars(
        select(Employee)
        .where(Employee.active)
        .order_by(Employee.display_order, Employee.code)
    ).all()
    created: list[dict[str, Any]] = []
    for employee in employees:
        if employee.id in existing_employee_ids:
            continue
        if not any(
            employee.is_available(day)
            for day in _date_range(period.start_date, period.end_date)
        ):
            continue
        holiday_overridden = employee.default_holiday_target_units > 0
        setting = PeriodEmployeeSetting(
            period_id=period.id,
            employee_id=employee.id,
            holiday_target_units=(
                employee.default_holiday_target_units
                if holiday_overridden
                else period.default_holiday_target_units
            ),
            paid_leave_target_units=employee.default_paid_leave_target_units,
            holiday_overridden=holiday_overridden,
        )
        session.add(setting)
        existing_employee_ids.add(employee.id)
        created.append(
            {
                "employee_id": employee.id,
                "employee_name": employee.name,
                "holiday_target_units": setting.holiday_target_units,
                "paid_leave_target_units": setting.paid_leave_target_units,
            }
        )
    if created:
        session.flush()
    return created


def _date_range(start, end):
    current = start
    while current <= end:
        yield current
        current = current.fromordinal(current.toordinal() + 1)
