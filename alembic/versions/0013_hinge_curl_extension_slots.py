"""split the hinge and quad slots: deadlifts into hip_hinge, leg curls into hamstring_curl, leg extensions into quad_isolation

Data only. Moves exercises (and their logged history rows) to the slots their kind of lift belongs in:
  glute         -> hip_hinge       deadlifts and good mornings (Hevy tags Deadlift (Barbell) "glutes")
  hip_hinge     -> hamstring_curl  leg curls, glute ham raises, nordics
  quad_compound -> quad_isolation  leg extensions, sissy squats
Every row it moves is recorded in slot_moves_0013 with its old slot, and the downgrade puts back exactly
those rows from that record. Past plans keep the slots they were planned with.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-31
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text
from sqlalchemy.engine import Connection

revision: str = "0013"
down_revision: Union[str, None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MOVES = "slot_moves_0013"

NEW_SLOT = """
    CASE
      WHEN slot = 'glute' AND (lower(name) LIKE '%deadlift%' OR lower(name) LIKE '%good morning%') THEN 'hip_hinge'
      WHEN slot = 'hip_hinge' AND (lower(name) LIKE '%curl%' OR lower(name) LIKE '%glute ham%'
                                   OR lower(name) LIKE '%nordic%') THEN 'hamstring_curl'
      WHEN slot = 'quad_compound' AND (lower(name) LIKE '%extension%' OR lower(name) LIKE '%sissy%') THEN 'quad_isolation'
    END
"""


def _set_slots(conn: Connection, column: str) -> None:
    """Set each recorded row's slot to its old_slot or new_slot."""
    for table in ("exercise_templates", "exercise_history"):
        conn.execute(text(f"""
            UPDATE {table} SET slot = (
                SELECT m.{column} FROM {MOVES} m WHERE m.table_name = '{table}' AND m.row_id = {table}.id
            )
            WHERE id IN (SELECT row_id FROM {MOVES} WHERE table_name = '{table}')
        """))


def move(conn: Connection) -> None:
    conn.execute(text(f"""
        CREATE TABLE {MOVES} (
            table_name VARCHAR(40) NOT NULL,
            row_id INTEGER NOT NULL,
            old_slot VARCHAR(100) NOT NULL,
            new_slot VARCHAR(100) NOT NULL,
            PRIMARY KEY (table_name, row_id)
        )
    """))
    conn.execute(text(f"""
        INSERT INTO {MOVES} (table_name, row_id, old_slot, new_slot)
        SELECT 'exercise_templates', id, slot, new_slot
        FROM (SELECT id, slot, {NEW_SLOT} AS new_slot FROM exercise_templates) t
        WHERE new_slot IS NOT NULL
    """))
    # History follows its exercise: the engine borrows a slot's last weight for a lift with none of its own.
    conn.execute(text(f"""
        INSERT INTO {MOVES} (table_name, row_id, old_slot, new_slot)
        SELECT 'exercise_history', h.id, h.slot, m.new_slot
        FROM exercise_history h
        JOIN exercise_templates t ON t.template_id = h.exercise_template_id
        JOIN {MOVES} m ON m.table_name = 'exercise_templates' AND m.row_id = t.id
        WHERE h.slot <> m.new_slot
    """))
    _set_slots(conn, "new_slot")


def restore(conn: Connection) -> None:
    _set_slots(conn, "old_slot")
    conn.execute(text(f"DROP TABLE {MOVES}"))


def upgrade() -> None:
    move(op.get_bind())


def downgrade() -> None:
    restore(op.get_bind())
