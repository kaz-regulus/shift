"""Initial schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-06-15
"""

from alembic import op

from shift_planner import models  # noqa: F401
from shift_planner.db import Base

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind())

