"""add goal line columns to program_state

Revision ID: 0004
Revises: 0003
Create Date: 2026-06-22
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("program_state", sa.Column("goal_line_start_date", sa.Date(), nullable=True))
    op.add_column("program_state", sa.Column("goal_line_rate", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("program_state", "goal_line_rate")
    op.drop_column("program_state", "goal_line_start_date")
