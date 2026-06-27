"""Add request-only shift type behavior.

Revision ID: 0004_request_only_shift_types
Revises: 0003_constraints_initial_settings
Create Date: 2026-06-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_request_only_shift_types"
down_revision = "0003_constraints_initial_settings"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return set()
    return {item["name"] for item in inspector.get_columns(table)}


def upgrade() -> None:
    shift_columns = _columns("shift_types")
    if "request_only" not in shift_columns:
        op.add_column(
            "shift_types",
            sa.Column(
                "request_only",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )

    connection = op.get_bind()
    request_only_codes = (
        "SHIFT_TRAINING",
        "SHIFT_TRIP",
        "SHIFT_PART_3",
        "SHIFT_PART_4",
        "TRAINING",
        "TRAVEL",
        "3_PART",
        "4_PART",
    )
    connection.execute(
        sa.text(
            "UPDATE shift_types SET request_only = 1 "
            "WHERE code IN :codes"
        ).bindparams(sa.bindparam("codes", expanding=True)),
        {"codes": request_only_codes},
    )

    shift_18 = connection.execute(
        sa.text("SELECT id FROM shift_types WHERE code = 'SHIFT_18'")
    ).scalar()
    old_3_late = connection.execute(
        sa.text("SELECT id FROM shift_types WHERE code = 'SHIFT_3_LATE'")
    ).scalar()
    if shift_18:
        connection.execute(
            sa.text(
                "UPDATE shift_types SET "
                "name = '⑱', symbol = '⑱', floor = 'FLOOR_3', category = 'LATE', "
                "active = 1, counts_as_work_day = 1, counts_toward_staffing = 1, "
                "requires_one_staffing = 1, request_only = 0, color_class = 'shift-late' "
                "WHERE id = :shift_id"
            ),
            {"shift_id": shift_18},
        )
    if shift_18 and old_3_late:
        connection.execute(
            sa.text(
                "UPDATE shift_types SET active = 0, requires_one_staffing = 0 "
                "WHERE id = :old_id"
            ),
            {"old_id": old_3_late},
        )
        connection.execute(
            sa.text(
                "UPDATE staffing_rules SET shift_type_id = :new_id "
                "WHERE shift_type_id = :old_id"
            ),
            {"new_id": shift_18, "old_id": old_3_late},
        )
        connection.execute(
            sa.text(
                "UPDATE shift_requests SET shift_type_id = :new_id "
                "WHERE shift_type_id = :old_id"
            ),
            {"new_id": shift_18, "old_id": old_3_late},
        )


def downgrade() -> None:
    if "request_only" in _columns("shift_types"):
        with op.batch_alter_table("shift_types") as batch:
            batch.drop_column("request_only")
