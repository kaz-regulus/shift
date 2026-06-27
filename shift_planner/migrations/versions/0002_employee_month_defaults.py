"""Add employee management and monthly holiday defaults.

Revision ID: 0002_employee_month_defaults
Revises: 0001_initial
Create Date: 2026-06-15
"""

from __future__ import annotations

from collections import Counter

import sqlalchemy as sa
from alembic import op

revision = "0002_employee_month_defaults"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    employee_columns = _columns("employees")
    with op.batch_alter_table("employees") as batch:
        if "display_order" not in employee_columns:
            batch.add_column(sa.Column("display_order", sa.Integer(), nullable=False, server_default="0"))
        if "can_work_night" not in employee_columns:
            batch.add_column(
                sa.Column("can_work_night", sa.Boolean(), nullable=False, server_default=sa.false())
            )
        if "can_be_night_leader" not in employee_columns:
            batch.add_column(
                sa.Column(
                    "can_be_night_leader",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )
            )

    period_columns = _columns("schedule_periods")
    with op.batch_alter_table("schedule_periods") as batch:
        if "default_holiday_target_units" not in period_columns:
            batch.add_column(
                sa.Column(
                    "default_holiday_target_units",
                    sa.Integer(),
                    nullable=False,
                    server_default="0",
                )
            )

    setting_columns = _columns("period_employee_settings")
    with op.batch_alter_table("period_employee_settings") as batch:
        if "holiday_overridden" not in setting_columns:
            batch.add_column(
                sa.Column(
                    "holiday_overridden",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.true(),
                )
            )

    connection = op.get_bind()
    employees = connection.execute(
        sa.text("SELECT id, night_max FROM employees ORDER BY code")
    ).all()
    for index, employee in enumerate(employees, start=1):
        connection.execute(
            sa.text(
                "UPDATE employees "
                "SET display_order = :display_order, can_work_night = :can_work_night "
                "WHERE id = :id"
            ),
            {
                "id": employee.id,
                "display_order": index * 10,
                "can_work_night": bool(employee.night_max),
            },
        )

    period_ids = connection.execute(sa.text("SELECT id FROM schedule_periods")).scalars()
    for period_id in period_ids:
        values = connection.execute(
            sa.text(
                "SELECT holiday_target_units FROM period_employee_settings "
                "WHERE period_id = :period_id"
            ),
            {"period_id": period_id},
        ).scalars()
        counts = Counter(values)
        default_units = counts.most_common(1)[0][0] if counts else 0
        connection.execute(
            sa.text(
                "UPDATE schedule_periods SET default_holiday_target_units = :units "
                "WHERE id = :period_id"
            ),
            {"period_id": period_id, "units": default_units},
        )


def downgrade() -> None:
    with op.batch_alter_table("period_employee_settings") as batch:
        batch.drop_column("holiday_overridden")
    with op.batch_alter_table("schedule_periods") as batch:
        batch.drop_column("default_holiday_target_units")
    with op.batch_alter_table("employees") as batch:
        batch.drop_column("can_be_night_leader")
        batch.drop_column("can_work_night")
        batch.drop_column("display_order")
