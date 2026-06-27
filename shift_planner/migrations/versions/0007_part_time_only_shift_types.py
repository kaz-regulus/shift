"""Add part-time only shift type flag.

Revision ID: 0007_part_time_only_shift_types
Revises: 0006_staffing_group_rules
Create Date: 2026-06-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_part_time_only_shift_types"
down_revision = "0006_staffing_group_rules"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return set()
    return {item["name"] for item in inspector.get_columns(table)}


def upgrade() -> None:
    if "part_time_only" not in _columns("shift_types"):
        op.add_column(
            "shift_types",
            sa.Column(
                "part_time_only",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )

    connection = op.get_bind()
    part_time_only_codes = (
        "SHIFT_PART_3",
        "SHIFT_PART_4",
        "3_PART",
        "4_PART",
    )
    connection.execute(
        sa.text(
            "UPDATE shift_types SET part_time_only = 1, request_only = 1 "
            "WHERE code IN :codes"
        ).bindparams(sa.bindparam("codes", expanding=True)),
        {"codes": part_time_only_codes},
    )


def downgrade() -> None:
    if "part_time_only" in _columns("shift_types"):
        with op.batch_alter_table("shift_types") as batch:
            batch.drop_column("part_time_only")
