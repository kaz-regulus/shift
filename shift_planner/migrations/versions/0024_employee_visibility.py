import sqlalchemy as sa
from alembic import op

revision = "0024_employee_visibility"
down_revision = "0023_group_zero"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("employees")
    if "hidden_from_list" not in {c["name"] for c in columns}:
        op.add_column("employees", sa.Column(
            "hidden_from_list", sa.Boolean(), nullable=False, server_default="0"
        ))


def downgrade() -> None:
    op.drop_column("employees", "hidden_from_list")
