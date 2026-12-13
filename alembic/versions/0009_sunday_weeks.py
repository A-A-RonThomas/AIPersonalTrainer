"""start weeks on Sunday: move upcoming Monday-start plans back one day

Each day keeps its weekday, so only a plan's Sunday changes date (from the end of the
week to the start). Past plans keep the dates they were trained on.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-12
"""
import json
from datetime import date, timedelta
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: Union[str, None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ORDER = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT id, start_date, status, plan_json FROM weekly_plans WHERE start_date >= :today ORDER BY week_number, id"),
        {"today": date.today()},
    ).all()
    rows = [r for r in rows if r.start_date.weekday() == 0]
    newest = {r.start_date: r.id for r in rows if r.status == "approved"}
    for r in rows:
        start = r.start_date - timedelta(days=1)
        plan = dict(r.plan_json)
        plan["start_date"] = start.isoformat()
        plan["days"] = sorted(plan["days"], key=lambda d: ORDER.index(d["day_of_week"]))
        # Hevy routine titles carry the date. Offer the re-push only for the plan in use,
        # not for one a later plan for the same week replaced.
        if newest.get(r.start_date) == r.id:
            plan["_unpushed_changes"] = True
        conn.execute(
            sa.text("UPDATE weekly_plans SET start_date = :start, plan_json = CAST(:plan AS jsonb) WHERE id = :id"),
            {"start": start, "plan": json.dumps(plan), "id": r.id},
        )


def downgrade() -> None:
    pass  # date_of() handles plans starting on any weekday, so the shifted plans stay valid
