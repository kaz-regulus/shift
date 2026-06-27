"""Add employee shift category bans.

Revision ID: 0010_employee_shift_category_bans
Revises: 0009_leader_post_night_and_rest_limit
Create Date: 2026-06-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_employee_shift_category_bans"
down_revision = "0009_leader_post_night_and_rest_limit"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "employee_shift_category_bans" in _tables():
        return
    op.create_table(
        "employee_shift_category_bans",
        sa.Column(
            "employee_id",
            sa.String(length=36),
            sa.ForeignKey("employees.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("category", sa.String(length=40), primary_key=True),
    )


def downgrade() -> None:
    if "employee_shift_category_bans" in _tables():
        op.drop_table("employee_shift_category_bans")
