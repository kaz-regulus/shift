"""Integrate shift categories into employee restrictions.

Revision ID: 0011_integrated_category_restrictions
Revises: 0010_employee_shift_category_bans
Create Date: 2026-06-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_integrated_category_restrictions"
down_revision = "0010_employee_shift_category_bans"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    connection = op.get_bind()
    if "employee_shift_category_bans" in tables:
        connection.execute(sa.text("DELETE FROM employee_shift_category_bans"))
    if "employee_shift_category_sequence_bans" not in tables:
        op.create_table(
            "employee_shift_category_sequence_bans",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "employee_id",
                sa.String(length=36),
                sa.ForeignKey("employees.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "preceding_shift_type_id",
                sa.String(length=36),
                sa.ForeignKey("shift_types.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("preceding_category", sa.String(length=40), nullable=True),
            sa.Column(
                "following_shift_type_id",
                sa.String(length=36),
                sa.ForeignKey("shift_types.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("following_category", sa.String(length=40), nullable=True),
            sa.CheckConstraint(
                "("
                "preceding_shift_type_id IS NOT NULL AND preceding_category IS NULL"
                ") OR ("
                "preceding_shift_type_id IS NULL AND preceding_category IS NOT NULL"
                ")",
                name="ck_category_sequence_preceding_one_target",
            ),
            sa.CheckConstraint(
                "("
                "following_shift_type_id IS NOT NULL AND following_category IS NULL"
                ") OR ("
                "following_shift_type_id IS NULL AND following_category IS NOT NULL"
                ")",
                name="ck_category_sequence_following_one_target",
            ),
        )
    if "employee_weekday_shift_category_bans" not in tables:
        op.create_table(
            "employee_weekday_shift_category_bans",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "employee_id",
                sa.String(length=36),
                sa.ForeignKey("employees.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("nth", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("weekday", sa.Integer(), nullable=False),
            sa.Column("category", sa.String(length=40), nullable=False),
            sa.UniqueConstraint(
                "employee_id",
                "nth",
                "weekday",
                "category",
                name="uq_employee_weekday_shift_category_ban",
            ),
            sa.CheckConstraint(
                "nth BETWEEN 0 AND 5", name="ck_weekday_category_ban_nth_range"
            ),
            sa.CheckConstraint(
                "weekday BETWEEN 0 AND 6",
                name="ck_weekday_category_ban_weekday_range",
            ),
        )


def downgrade() -> None:
    tables = _tables()
    if "employee_weekday_shift_category_bans" in tables:
        op.drop_table("employee_weekday_shift_category_bans")
    if "employee_shift_category_sequence_bans" in tables:
        op.drop_table("employee_shift_category_sequence_bans")
