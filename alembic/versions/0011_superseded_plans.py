"""one approved plan per week: earlier approved plans for the same week become "superseded"

Data only: status is already a free-text column. The newest approved plan for each start
date stays approved. Downgrade marks every superseded plan approved again.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        UPDATE weekly_plans SET status = 'superseded'
        WHERE status = 'approved'
          AND id NOT IN (SELECT MAX(id) FROM weekly_plans WHERE status = 'approved' GROUP BY start_date)
    """)


def downgrade() -> None:
    op.execute("UPDATE weekly_plans SET status = 'approved' WHERE status = 'superseded'")
