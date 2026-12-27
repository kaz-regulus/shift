import sqlalchemy as sa
from alembic import op

revision = "0019_condition_snapshot"
down_revision = "0018_employee_ignore_holiday_target"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("schedule_versions")
    if not any(column["name"] == "condition_snapshot" for column in columns):
        op.add_column("schedule_versions", sa.Column("condition_snapshot", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("schedule_versions", "condition_snapshot")
