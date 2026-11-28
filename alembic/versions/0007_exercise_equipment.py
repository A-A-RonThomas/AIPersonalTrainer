"""add equipment column to exercise_templates

Revision ID: 0007
Revises: 0006
Create Date: 2026-10-18
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("exercise_templates", sa.Column("equipment", sa.String(50), nullable=True))


def downgrade() -> None:
    op.drop_column("exercise_templates", "equipment")
