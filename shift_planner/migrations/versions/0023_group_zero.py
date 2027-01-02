"""Allow zero for group minima without disabling floor selection."""
import sqlalchemy as sa
from alembic import op

revision = "0023_group_zero"
down_revision = "0022_group_floors"
branch_labels = None
depends_on = None


def _rebuild(allow_zero: bool) -> None:
    # SQLite batch recreation omits unnamed CHECKs, so supply both explicitly.
    positive = "count BETWEEN 1 AND 9999"
    if allow_zero:
        positive += " OR (group_rule_id IS NOT NULL AND count = 0)"
    checks = (
        sa.CheckConstraint("(shift_type_id IS NULL) <> (group_rule_id IS NULL)"),
        sa.CheckConstraint(f"count IS NULL OR (typeof(count) = 'integer' AND ({positive}))"),
    )
    with op.batch_alter_table("staffing_exceptions", recreate="always", table_args=checks):
        pass


def upgrade() -> None:
    _rebuild(True)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM staffing_exceptions WHERE count = 0")):
        raise ValueError("勤務グループの0名設定を解除してから戻してください")
    _rebuild(False)
