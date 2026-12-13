"""The migrations use Postgres features, so this only runs with TEST_DATABASE_URL set (as on GitHub)."""

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.database import Base, engine
from conftest import TEST_DATABASE_URL


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs Postgres (TEST_DATABASE_URL)")
def test_migrations_build_the_tables_the_models_expect():
    def wipe():
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
    wipe()
    try:
        command.upgrade(Config("alembic.ini"), "head")
        inspector = inspect(engine)
        for table in Base.metadata.sorted_tables:
            assert {c["name"] for c in inspector.get_columns(table.name)} == {c.name for c in table.columns}, table.name
    finally:
        wipe()
