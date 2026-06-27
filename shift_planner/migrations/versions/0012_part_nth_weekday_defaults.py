"""Add nth weekday defaults.

Revision ID: 0012_part_nth_weekday_defaults
Revises: 0011_integrated_category_restrictions
Create Date: 2026-06-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from shift_planner.domain import RequestType

revision = "0012_part_nth_weekday_defaults"
down_revision = "0011_integrated_category_restrictions"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "employee_part_nth_weekday_defaults" in _tables():
        return
    op.create_table(
        "employee_part_nth_weekday_defaults",
        sa.Column(
            "employee_id",
            sa.String(length=36),
            sa.ForeignKey("employees.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("nth", sa.Integer(), primary_key=True),
        sa.Column("weekday", sa.Integer(), primary_key=True),
        sa.Column("request_type", sa.Enum(RequestType), nullable=True),
        sa.Column(
            "shift_type_id",
            sa.String(length=36),
            sa.ForeignKey("shift_types.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.CheckConstraint(
            "nth BETWEEN 1 AND 5", name="ck_part_nth_default_nth_range"
        ),
        sa.CheckConstraint(
            "weekday BETWEEN 0 AND 6", name="ck_part_nth_default_weekday_range"
        ),
    )


def downgrade() -> None:
    if "employee_part_nth_weekday_defaults" in _tables():
        op.drop_table("employee_part_nth_weekday_defaults")
