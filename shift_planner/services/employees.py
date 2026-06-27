from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from shift_planner.models import Employee


def next_employee_code(session: Session) -> str:
    codes = session.scalars(select(Employee.code)).all()
    numbers = [
        int(code[1:])
        for code in codes
        if code.startswith("E") and code[1:].isdigit()
    ]
    return f"E{max(numbers, default=0) + 1:04d}"


def employee_code_for_index(index: int) -> str:
    return f"E{index:04d}"


def employee_code_order(session: Session) -> list[Employee]:
    return session.scalars(
        select(Employee).order_by(Employee.display_order, Employee.name, Employee.id)
    ).all()


def normalize_employee_codes(
    session: Session,
    *,
    create_backup: bool = True,
    reason: str = "before-employee-code-normalize",
) -> dict[str, object]:
    employees = employee_code_order(session)
    updates = [
        (employee, employee_code_for_index(index))
        for index, employee in enumerate(employees, start=1)
        if employee.code != employee_code_for_index(index)
    ]
    if not updates:
        return {"changed": False, "count": 0, "backup_name": None}

    backup_name = None
    if create_backup:
        from shift_planner.services.backup import create_backup_zip

        backup_name = create_backup_zip(reason=reason, copy_external=False).name

    for index, employee in enumerate(employees, start=1):
        employee.code = f"__TMP_EMPLOYEE_CODE_{index:04d}_{employee.id}"
    session.flush()
    for index, employee in enumerate(employees, start=1):
        employee.code = employee_code_for_index(index)
    session.commit()
    return {"changed": True, "count": len(employees), "backup_name": backup_name}


def normalize_extra_early_max_defaults(session: Session) -> int:
    employees = session.scalars(
        select(Employee).where(Employee.extra_early_max == 0)
    ).all()
    for employee in employees:
        employee.extra_early_max = 1
    if employees:
        session.commit()
    return len(employees)


def sync_night_capabilities(session: Session, employee: Employee) -> None:
    # Kept as a compatibility hook for older call sites. Night eligibility is now
    # evaluated directly from Employee flags and floor restrictions.
    _ = (session, employee)
