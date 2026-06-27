"""Add extra early shift type.

Revision ID: 0013_extra_early_shift_type
Revises: 0012_part_nth_weekday_defaults
Create Date: 2026-06-23
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0013_extra_early_shift_type"
down_revision = "0012_part_nth_weekday_defaults"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return set()
    return {item["name"] for item in inspector.get_columns(table)}


def _early_credit_shift_id() -> str | None:
    connection = op.get_bind()
    for code in ("SHIFT_EARLY_COMMON", "FREE_EARLY", "SHIFT_EARLY"):
        shift_id = connection.scalar(
            sa.text("SELECT id FROM shift_types WHERE code = :code"),
            {"code": code},
        )
        if shift_id:
            return str(shift_id)
    shift_id = connection.scalar(
        sa.text(
            "SELECT id FROM shift_types "
            "WHERE category = 'EARLY' AND floor = 'COMMON' "
            "AND holiday_units = 0 AND paid_leave_units = 0 "
            "ORDER BY display_order, symbol LIMIT 1"
        )
    )
    return str(shift_id) if shift_id else None


def upgrade() -> None:
    columns = _columns("shift_types")
    if not columns:
        return
    connection = op.get_bind()
    credit_id = _early_credit_shift_id()
    if credit_id is None:
        return
    existing_id = connection.scalar(
        sa.text("SELECT id FROM shift_types WHERE code = :code"),
        {"code": "SHIFT_EXTRA_EARLY"},
    )
    if existing_id is None:
        existing_id = connection.scalar(
            sa.text("SELECT id FROM shift_types WHERE symbol = :symbol"),
            {"symbol": "バ早"},
        )
        if existing_id is not None:
            connection.execute(
                sa.text("UPDATE shift_types SET code = :code WHERE id = :id"),
                {"code": "SHIFT_EXTRA_EARLY", "id": existing_id},
            )
    if existing_id is None:
        max_order = connection.scalar(sa.text("SELECT MAX(display_order) FROM shift_types")) or 0
        early_order = (
            connection.scalar(
                sa.text("SELECT display_order FROM shift_types WHERE id = :id"),
                {"id": credit_id},
            )
            if credit_id
            else None
        )
        now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
        values = {
            "id": "SHIFT_EXTRA_EARLY",
            "code": "SHIFT_EXTRA_EARLY",
            "name": "バイト早出",
            "symbol": "バ早",
            "floor": "COMMON",
            "category": "EARLY",
            "active": 1,
            "display_order": int(early_order or max_order) + 1,
            "staffing_credit_shift_id": credit_id,
            "holiday_units": 2,
            "paid_leave_units": 0,
            "counts_as_work_day": 1,
            "counts_toward_staffing": 1,
            "requires_one_staffing": 0,
            "allow_without_staffing_rule": 0,
            "request_only": 0,
            "part_time_only": 0,
            "is_night_leader": 0,
            "successor_day1_id": None,
            "successor_day2_id": None,
            "color_class": "shift-early",
            "created_at": now,
            "updated_at": now,
        }
        insert_columns = [column for column in values if column in columns]
        connection.execute(
            sa.text(
                "INSERT INTO shift_types ("
                + ", ".join(insert_columns)
                + ") VALUES ("
                + ", ".join(f":{column}" for column in insert_columns)
                + ")"
            ),
            {column: values[column] for column in insert_columns},
        )
        existing_id = "SHIFT_EXTRA_EARLY"
    connection.execute(
        sa.text(
            "UPDATE shift_types SET "
            "name = :name, symbol = :symbol, floor = 'COMMON', category = 'EARLY', "
            "active = 1, staffing_credit_shift_id = :credit_id, holiday_units = 2, "
            "paid_leave_units = 0, counts_as_work_day = 1, counts_toward_staffing = 1, "
            "requires_one_staffing = 0, allow_without_staffing_rule = 0, "
            "request_only = 0, part_time_only = 0, is_night_leader = 0, "
            "color_class = COALESCE(NULLIF(color_class, ''), 'shift-early') "
            "WHERE id = :id"
        ),
        {
            "id": existing_id,
            "name": "バイト早出",
            "symbol": "バ早",
            "credit_id": credit_id,
        },
    )


def downgrade() -> None:
    connection = op.get_bind()
    shift_id = connection.scalar(
        sa.text("SELECT id FROM shift_types WHERE code = 'SHIFT_EXTRA_EARLY'")
    )
    if not shift_id:
        return
    references = 0
    for table, column in (
        ("assignments", "shift_type_id"),
        ("shift_requests", "shift_type_id"),
        ("staffing_group_rule_members", "shift_type_id"),
        ("employee_shift_bans", "shift_type_id"),
    ):
        references += int(
            connection.scalar(
                sa.text(f"SELECT COUNT(*) FROM {table} WHERE {column} = :id"),
                {"id": shift_id},
            )
            or 0
        )
    if references:
        connection.execute(
            sa.text("UPDATE shift_types SET active = 0 WHERE id = :id"),
            {"id": shift_id},
        )
    else:
        connection.execute(
            sa.text("DELETE FROM shift_types WHERE id = :id"),
            {"id": shift_id},
        )
