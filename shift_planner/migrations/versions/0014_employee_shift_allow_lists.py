"""Add employee shift allow lists.

Revision ID: 0014_employee_shift_allow_lists
Revises: 0013_extra_early_shift_type
Create Date: 2026-06-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_employee_shift_allow_lists"
down_revision = "0013_extra_early_shift_type"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "employee_shift_allow_lists" in _tables():
        return
    op.create_table(
        "employee_shift_allow_lists",
        sa.Column(
            "employee_id",
            sa.String(length=36),
            sa.ForeignKey("employees.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "shift_type_id",
            sa.String(length=36),
            sa.ForeignKey("shift_types.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
    )


def downgrade() -> None:
    if "employee_shift_allow_lists" in _tables():
        op.drop_table("employee_shift_allow_lists")
