import sqlalchemy as sa
from alembic import op

revision = "0020_remembered_settings"
down_revision = "0019_condition_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("employees")
    if not any(column["name"] == "remembered_settings" for column in columns):
        op.add_column(
            "employees",
            sa.Column("remembered_settings", sa.JSON(), nullable=False, server_default="{}"),
        )


def downgrade() -> None:
    op.drop_column("employees", "remembered_settings")
