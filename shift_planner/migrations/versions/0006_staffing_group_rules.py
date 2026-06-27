"""Add staffing group lower-bound rules.

Revision ID: 0006_staffing_group_rules
Revises: 0005_repair_shift_18_floor_enum
Create Date: 2026-06-18
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import op

from shift_planner.domain import RuleScope

revision = "0006_staffing_group_rules"
down_revision = "0005_repair_shift_18_floor_enum"
branch_labels = None
depends_on = None


DEFAULT_MEMBER_CODES = (
    "SHIFT_EARLY_COMMON",
    "SHIFT_18",
    "SHIFT_EARLY_REST",
    "SHIFT_EARLY_PAID_LEAVE",
)
DEFAULT_GROUPS = (
    ("早出グループ 月曜 4名以上", 0, 4),
    ("早出グループ 木曜 4名以上", 3, 4),
    ("早出グループ 火曜 3名以上", 1, 3),
    ("早出グループ 金曜 3名以上", 4, 3),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _seed_default_groups() -> None:
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id, code FROM shift_types WHERE code IN :codes").bindparams(
            sa.bindparam("codes", expanding=True)
        ),
        {"codes": DEFAULT_MEMBER_CODES},
    ).all()
    shift_ids_by_code = {row.code: row.id for row in rows}
    if set(DEFAULT_MEMBER_CODES) - set(shift_ids_by_code):
        return

    existing_names = set(
        connection.execute(
            sa.text("SELECT name FROM staffing_group_rules WHERE name IN :names").bindparams(
                sa.bindparam("names", expanding=True)
            ),
            {"names": [name for name, _weekday, _min_count in DEFAULT_GROUPS]},
        ).scalars()
    )
    member_ids = [shift_ids_by_code[code] for code in DEFAULT_MEMBER_CODES]
    for name, weekday, min_count in DEFAULT_GROUPS:
        if name in existing_names:
            continue
        group_id = str(uuid.uuid4())
        connection.execute(
            sa.text(
                "INSERT INTO staffing_group_rules "
                "(id, name, scope, weekday, target_date, min_count, active, created_at, updated_at) "
                "VALUES (:id, :name, :scope, :weekday, NULL, :min_count, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {
                "id": group_id,
                "name": name,
                "scope": RuleScope.WEEKDAY.value,
                "weekday": weekday,
                "min_count": min_count,
            },
        )
        for shift_id in member_ids:
            connection.execute(
                sa.text(
                    "INSERT INTO staffing_group_rule_members (group_rule_id, shift_type_id) "
                    "VALUES (:group_rule_id, :shift_type_id)"
                ),
                {"group_rule_id": group_id, "shift_type_id": shift_id},
            )


def upgrade() -> None:
    tables = _tables()
    if "staffing_group_rules" not in tables:
        op.create_table(
            "staffing_group_rules",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("scope", sa.Enum(RuleScope), nullable=False),
            sa.Column("weekday", sa.Integer(), nullable=True),
            sa.Column("target_date", sa.Date(), nullable=True),
            sa.Column("min_count", sa.Integer(), nullable=False),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.CheckConstraint("min_count >= 0", name="ck_staffing_group_min_nonnegative"),
            sa.CheckConstraint(
                "weekday IS NULL OR weekday BETWEEN 0 AND 6",
                name="ck_staffing_group_weekday_range",
            ),
        )
    if "staffing_group_rule_members" not in tables:
        op.create_table(
            "staffing_group_rule_members",
            sa.Column(
                "group_rule_id",
                sa.String(length=36),
                sa.ForeignKey("staffing_group_rules.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "shift_type_id",
                sa.String(length=36),
                sa.ForeignKey("shift_types.id", ondelete="RESTRICT"),
                primary_key=True,
            ),
        )
    _seed_default_groups()


def downgrade() -> None:
    tables = _tables()
    if "staffing_group_rule_members" in tables:
        op.drop_table("staffing_group_rule_members")
    if "staffing_group_rules" in tables:
        op.drop_table("staffing_group_rules")
