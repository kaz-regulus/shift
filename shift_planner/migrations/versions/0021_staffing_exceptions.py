import sqlalchemy as sa
from alembic import op

revision = "0021_staffing_exceptions"
down_revision = "0020_remembered_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("staffing_exceptions"):
        return
    op.create_table(
        "staffing_exceptions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("period_id", sa.String(36), sa.ForeignKey("schedule_periods.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_date", sa.Date(), nullable=False),
        sa.Column("shift_type_id", sa.String(36), sa.ForeignKey("shift_types.id", ondelete="RESTRICT")),
        sa.Column("group_rule_id", sa.String(36), sa.ForeignKey("staffing_group_rules.id", ondelete="RESTRICT")),
        sa.Column("count", sa.Integer()),
        sa.CheckConstraint("(shift_type_id IS NULL) <> (group_rule_id IS NULL)"),
        sa.CheckConstraint("count IS NULL OR (typeof(count) = 'integer' AND count BETWEEN 1 AND 9999)"),
        sa.UniqueConstraint("period_id", "target_date", "shift_type_id"),
        sa.UniqueConstraint("period_id", "target_date", "group_rule_id"),
    )


def downgrade() -> None:
    op.drop_table("staffing_exceptions")
