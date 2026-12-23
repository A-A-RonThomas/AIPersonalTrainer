"""store each prescription with its evidence, and its outcome once synced

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-23
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "prescriptions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("rx_id", sa.String(32), nullable=False, unique=True),
        sa.Column("plan_id", sa.Integer(), sa.ForeignKey("weekly_plans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("day_of_week", sa.String(10), nullable=False),
        sa.Column("slot", sa.String(100), nullable=False),
        sa.Column("exercise_template_id", sa.String(100), nullable=False),
        sa.Column("exercise_name", sa.String(200), nullable=False),
        sa.Column("sets", sa.Integer(), nullable=False),
        sa.Column("reps", sa.Integer(), nullable=False),
        sa.Column("load_lbs", sa.Float(), nullable=False),
        sa.Column("target_rpe", sa.Float(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence", JSONB(), nullable=False, server_default="{}"),
        sa.Column("engine_suggestion", JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("history_id", sa.Integer(), sa.ForeignKey("exercise_history.id", ondelete="SET NULL"), nullable=True),
        sa.Column("outcome", JSONB(), nullable=True),
    )
    op.create_index("ix_prescriptions_template", "prescriptions", ["exercise_template_id"])


def downgrade() -> None:
    op.drop_index("ix_prescriptions_template", table_name="prescriptions")
    op.drop_table("prescriptions")
