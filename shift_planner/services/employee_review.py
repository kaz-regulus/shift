"""Compare the entire pending employee batch against one consistent local snapshot."""

import hashlib
import json

from sqlalchemy.orm import Session

from shift_planner.schemas import EmployeeBatchPayload
from shift_planner.services.employee_checks import employee_checks
from shift_planner.services.master_batch import apply_employee_batch


def issue_key(issue):
    return tuple(issue.get(field) for field in (
        "code", "employee_id", "target_date", "subject", "field"
    ))


def changed_warnings(before, after):
    previous = {}
    for issue in before:
        if issue["severity"] == "warning":
            key = issue_key(issue)
            previous[key] = max(previous.get(key, 0), issue.get("shortage") or 0)
    return [
        issue for issue in after
        if issue["severity"] == "warning"
        and (issue.get("shortage") or 0) > previous.get(issue_key(issue), -1)
    ]


def _token(payload, before, after):
    # Generated DB ids change on retry. Bind confirmation to the client ids instead.
    def canonical(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)

    data = [
        payload.model_dump(mode="json", exclude={"confirmed_warning_token"}),
        sorted(map(canonical, before)),
        sorted(map(canonical, after)),
    ]
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def reviewed_batch(session: Session, payload: EmployeeBatchPayload):
    # SQLite's default transaction mode does not lock on the first SELECT.
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    before = employee_checks(session, payload.period_id)
    result = apply_employee_batch(session, payload, commit=False)
    session.expire_all()
    after = employee_checks(session, payload.period_id)
    aliases = {row["id"]: row["client_id"] for row in result["created"]}
    preview = [
        {**item, "employee_id": aliases.get(item.get("employee_id"), item.get("employee_id"))}
        for item in after
    ]
    warnings = changed_warnings(before, preview)
    if warnings:
        token = _token(payload, before, preview)
        if token != payload.confirmed_warning_token:
            session.rollback()
            return {
                "error": "新規または悪化した警告があります。内容を確認してください。",
                "checks": preview, "warnings": warnings, "warning_token": token,
            }, 409
    session.commit()
    return {**result, "checks": after}, 200
