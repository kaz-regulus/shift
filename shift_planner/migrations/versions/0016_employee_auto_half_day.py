"""Add employee auto half-day generation flag.

Revision ID: 0016_employee_auto_half_day
Revises: 0015_employee_staffing_count_exclusion
Create Date: 2026-06-27
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_employee_auto_half_day"
down_revision = "0015_employee_staffing_count_exclusion"
branch_labels = None
depends_on = None


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    if "can_auto_half_day" in _columns("employees"):
        return
    op.add_column(
        "employees",
        sa.Column(
            "can_auto_half_day",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )


def downgrade() -> None:
    if "can_auto_half_day" in _columns("employees"):
        op.drop_column("employees", "can_auto_half_day")
