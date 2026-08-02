"""Add employee employment date columns.

Revision ID: 0017_employee_employment_dates
Revises: 0016_employee_auto_half_day
Create Date: 2026-08-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_employee_employment_dates"
down_revision = "0016_employee_auto_half_day"
branch_labels = None
depends_on = None


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    columns = _columns("employees")
    if "hired_on" not in columns:
        op.add_column("employees", sa.Column("hired_on", sa.Date(), nullable=True))
    if "retired_on" not in columns:
        op.add_column("employees", sa.Column("retired_on", sa.Date(), nullable=True))


def downgrade() -> None:
    columns = _columns("employees")
    if "retired_on" in columns:
        op.drop_column("employees", "retired_on")
    if "hired_on" in columns:
        op.drop_column("employees", "hired_on")
