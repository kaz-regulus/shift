"""Add restriction based scheduling settings.

Revision ID: 0003_constraints_initial_settings
Revises: 0002_employee_month_defaults
Create Date: 2026-06-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from shift_planner.domain import RequestType

revision = "0003_constraints_initial_settings"
down_revision = "0002_employee_month_defaults"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return set()
    return {item["name"] for item in inspector.get_columns(table)}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    employee_columns = _columns("employees")
    if "can_cross_floor_support" not in employee_columns:
        op.add_column(
            "employees",
            sa.Column(
                "can_cross_floor_support",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
    if "default_holiday_target_units" not in employee_columns:
        op.add_column(
            "employees",
            sa.Column(
                "default_holiday_target_units",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )
    if "default_paid_leave_target_units" not in employee_columns:
        op.add_column(
            "employees",
            sa.Column(
                "default_paid_leave_target_units",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )

    shift_columns = _columns("shift_types")
    if "requires_one_staffing" not in shift_columns:
        op.add_column(
            "shift_types",
            sa.Column(
                "requires_one_staffing",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )

    tables = _tables()
    if "employee_shift_bans" not in tables:
        op.create_table(
            "employee_shift_bans",
            sa.Column(
                "employee_id",
                sa.String(length=36),
                sa.ForeignKey("employees.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "shift_type_id",
                sa.String(length=36),
                sa.ForeignKey("shift_types.id", ondelete="CASCADE"),
                primary_key=True,
            ),
        )
    if "employee_shift_sequence_bans" not in tables:
        op.create_table(
            "employee_shift_sequence_bans",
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
                nullable=False,
            ),
            sa.Column(
                "following_shift_type_id",
                sa.String(length=36),
                sa.ForeignKey("shift_types.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.UniqueConstraint(
                "employee_id",
                "preceding_shift_type_id",
                "following_shift_type_id",
                name="uq_employee_sequence_ban",
            ),
        )
    if "employee_weekday_shift_bans" not in tables:
        op.create_table(
            "employee_weekday_shift_bans",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "employee_id",
                sa.String(length=36),
                sa.ForeignKey("employees.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("nth", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("weekday", sa.Integer(), nullable=False),
            sa.Column(
                "shift_type_id",
                sa.String(length=36),
                sa.ForeignKey("shift_types.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.UniqueConstraint(
                "employee_id",
                "nth",
                "weekday",
                "shift_type_id",
                name="uq_employee_weekday_shift_ban",
            ),
            sa.CheckConstraint("nth BETWEEN 0 AND 5", name="ck_weekday_ban_nth_range"),
            sa.CheckConstraint(
                "weekday BETWEEN 0 AND 6", name="ck_weekday_ban_weekday_range"
            ),
        )
    if "employee_part_weekly_defaults" not in tables:
        op.create_table(
            "employee_part_weekly_defaults",
            sa.Column(
                "employee_id",
                sa.String(length=36),
                sa.ForeignKey("employees.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("weekday", sa.Integer(), primary_key=True),
            sa.Column("request_type", sa.Enum(RequestType), nullable=True),
            sa.Column(
                "shift_type_id",
                sa.String(length=36),
                sa.ForeignKey("shift_types.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.CheckConstraint(
                "weekday BETWEEN 0 AND 6", name="ck_part_default_weekday_range"
            ),
        )


def downgrade() -> None:
    tables = _tables()
    for table in (
        "employee_part_weekly_defaults",
        "employee_weekday_shift_bans",
        "employee_shift_sequence_bans",
        "employee_shift_bans",
    ):
        if table in tables:
            op.drop_table(table)
    with op.batch_alter_table("shift_types") as batch:
        if "requires_one_staffing" in _columns("shift_types"):
            batch.drop_column("requires_one_staffing")
    with op.batch_alter_table("employees") as batch:
        columns = _columns("employees")
        if "default_paid_leave_target_units" in columns:
            batch.drop_column("default_paid_leave_target_units")
        if "default_holiday_target_units" in columns:
            batch.drop_column("default_holiday_target_units")
        if "can_cross_floor_support" in columns:
            batch.drop_column("can_cross_floor_support")
