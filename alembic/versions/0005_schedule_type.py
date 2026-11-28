"""add schedule_type column to program_state

Revision ID: 0005
Revises: 0004
Create Date: 2026-09-20
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "program_state",
        sa.Column("schedule_type", sa.String(20), nullable=False, server_default="upper_lower"),
    )


def downgrade() -> None:
    op.drop_column("program_state", "schedule_type")
