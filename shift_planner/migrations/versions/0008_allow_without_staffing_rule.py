"""Add shift flag for flexible staffing-rule gaps.

Revision ID: 0008_allow_without_staffing_rule
Revises: 0007_part_time_only_shift_types
Create Date: 2026-06-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_allow_without_staffing_rule"
down_revision = "0007_part_time_only_shift_types"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return set()
    return {item["name"] for item in inspector.get_columns(table)}


def upgrade() -> None:
    if "allow_without_staffing_rule" not in _columns("shift_types"):
        op.add_column(
            "shift_types",
            sa.Column(
                "allow_without_staffing_rule",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )

    connection = op.get_bind()
    connection.execute(
        sa.text(
            "UPDATE shift_types SET allow_without_staffing_rule = 1 "
            "WHERE code IN :codes"
        ).bindparams(sa.bindparam("codes", expanding=True)),
        {"codes": ("SHIFT_EARLY_COMMON", "FREE_EARLY")},
    )


def downgrade() -> None:
    if "allow_without_staffing_rule" in _columns("shift_types"):
        with op.batch_alter_table("shift_types") as batch:
            batch.drop_column("allow_without_staffing_rule")
