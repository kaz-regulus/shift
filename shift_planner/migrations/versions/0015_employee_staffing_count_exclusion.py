"""Add employee staffing count exclusion.

Revision ID: 0015_employee_staffing_count_exclusion
Revises: 0014_employee_shift_allow_lists
Create Date: 2026-06-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_employee_staffing_count_exclusion"
down_revision = "0014_employee_shift_allow_lists"
branch_labels = None
depends_on = None


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    if "excluded_from_staffing_count" in _columns("employees"):
        return
    op.add_column(
        "employees",
        sa.Column(
            "excluded_from_staffing_count",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    if "excluded_from_staffing_count" in _columns("employees"):
        op.drop_column("employees", "excluded_from_staffing_count")
