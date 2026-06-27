"""Repair leader post-night shift and rest streak rules.

Revision ID: 0009_leader_post_night_and_rest_limit
Revises: 0008_allow_without_staffing_rule
Create Date: 2026-06-18
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0009_leader_post_night_and_rest_limit"
down_revision = "0008_allow_without_staffing_rule"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return set()
    return {item["name"] for item in inspector.get_columns(table)}


def upgrade() -> None:
    columns = _columns("shift_types")
    if not columns:
        return
    connection = op.get_bind()
    leader_post_id = "SHIFT_LEADER_POST_NIGHT"
    leader_night_id = connection.scalar(
        sa.text("SELECT id FROM shift_types WHERE code = :code"),
        {"code": "SHIFT_NIGHT_LEADER"},
    )
    if leader_night_id is None:
        return
    existing = connection.scalar(
        sa.text("SELECT id FROM shift_types WHERE code = :code"),
        {"code": leader_post_id},
    )
    if existing is None:
        max_order = connection.scalar(sa.text("SELECT MAX(display_order) FROM shift_types")) or 0
        night_order = connection.scalar(
            sa.text("SELECT display_order FROM shift_types WHERE code = :code"),
            {"code": "SHIFT_NIGHT_LEADER"},
        )
        display_order = int(night_order or max_order) + 1
        now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
        values = {
            "id": leader_post_id,
            "code": leader_post_id,
            "name": "夜勤リーダー明け",
            "symbol": "ア",
            "floor": "NONE",
            "category": "POST_NIGHT",
            "active": 1,
            "display_order": display_order,
            "staffing_credit_shift_id": None,
            "holiday_units": 0,
            "paid_leave_units": 0,
            "counts_as_work_day": 1,
            "counts_toward_staffing": 0,
            "requires_one_staffing": 0,
            "allow_without_staffing_rule": 0,
            "request_only": 0,
            "part_time_only": 0,
            "is_night_leader": 0,
            "successor_day1_id": None,
            "successor_day2_id": None,
            "color_class": "shift-post-night",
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

    connection.execute(
        sa.text(
            "UPDATE shift_types "
            "SET successor_day1_id = :leader_post_id "
            "WHERE code = 'SHIFT_NIGHT_LEADER'"
        ),
        {"leader_post_id": leader_post_id},
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "UPDATE shift_types "
            "SET successor_day1_id = 'SHIFT_POST_NIGHT' "
            "WHERE code = 'SHIFT_NIGHT_LEADER' "
            "AND successor_day1_id = 'SHIFT_LEADER_POST_NIGHT'"
        )
    )
    connection.execute(
        sa.text(
            "DELETE FROM shift_types "
            "WHERE code = 'SHIFT_LEADER_POST_NIGHT' "
            "AND NOT EXISTS ("
            "SELECT 1 FROM assignments WHERE assignments.shift_type_id = shift_types.id"
            ")"
        )
    )
