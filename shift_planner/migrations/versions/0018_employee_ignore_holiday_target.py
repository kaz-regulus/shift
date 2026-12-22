"""Add employee holiday target exclusion.

Revision ID: 0018_employee_ignore_holiday_target
Revises: 0017_employee_employment_dates
Create Date: 2026-09-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018_employee_ignore_holiday_target"
down_revision = "0017_employee_employment_dates"
branch_labels = None
depends_on = None


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    if "ignore_holiday_target" in _columns("employees"):
        return
    op.add_column(
        "employees",
        sa.Column(
            "ignore_holiday_target",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    if "ignore_holiday_target" in _columns("employees"):
        op.drop_column("employees", "ignore_holiday_target")
