"""Repair shift floor enum values after request-only migration.

Revision ID: 0005_repair_shift_18_floor_enum
Revises: 0004_request_only_shift_types
Create Date: 2026-06-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_repair_shift_18_floor_enum"
down_revision = "0004_request_only_shift_types"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text("UPDATE shift_types SET floor = 'FLOOR_3' WHERE floor = '3F'")
    )
    connection.execute(
        sa.text("UPDATE shift_types SET floor = 'FLOOR_4' WHERE floor = '4F'")
    )


def downgrade() -> None:
    pass
