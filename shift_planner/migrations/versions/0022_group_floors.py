import sqlalchemy as sa
from alembic import op

revision = "0022_group_floors"
down_revision = "0021_staffing_exceptions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("staffing_group_rules")
    if "allowed_floors" not in {c["name"] for c in columns}:
        op.add_column("staffing_group_rules", sa.Column(
            "allowed_floors", sa.JSON(), nullable=False, server_default="{}"
        ))


def downgrade() -> None:
    op.drop_column("staffing_group_rules", "allowed_floors")
