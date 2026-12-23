"""Tests never touch real data: they run on a throwaway database, and Hevy and Garmin are blocked.

SQLite by default. Set TEST_DATABASE_URL to run on Postgres; the database name must end in
"_test" because its tables are dropped between tests.
"""

import os
import tempfile
from datetime import date
from pathlib import Path

# Set before anything imports app.config: environment variables win over .env.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
if TEST_DATABASE_URL and not TEST_DATABASE_URL.split("?")[0].endswith("_test"):
    raise RuntimeError('TEST_DATABASE_URL must name a database ending in "_test" — its tables get dropped.')
_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.update(
    DATABASE_URL=TEST_DATABASE_URL or f"sqlite:///{Path(_tmp.name, 'trainer.db').as_posix()}",
    HEVY_API_KEY="test", GARMIN_API_KEY="test", GARMIN_PROFILE="Me",
    MCP_API_KEY="", MCP_PUBLIC_HOST="", MCP_ALLOWED_HOSTS="",
)

import httpx
import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles

import app.mcp_server.server as server
import app.routers.today as today_router
from app.database import Base, SessionLocal, engine
from app.engine.skeleton import DAY_TYPE_SLOTS
from app.garmin.adapter import GarminClient
from app.hevy.adapter import HevyClient, HevyNotFound
from app.models import ExerciseTemplate, ProgramState, WeeklyPlan
from app.services import health, planning


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(*_args, **_kwargs):
    return "JSON"


@pytest.fixture(autouse=True)
def no_real_services(monkeypatch):
    def blocked(*_args, **_kwargs):
        raise AssertionError("a test tried to reach a real service")
    for method in ("get", "post", "put"):
        monkeypatch.setattr(httpx, method, blocked)
    monkeypatch.setattr(GarminClient, "daily", blocked)


@pytest.fixture
def set_today(monkeypatch):
    """Pin the calendar for every module that asks what day it is."""
    def _set(year: int, month: int, day: int) -> None:
        class FixedDate(date):
            @classmethod
            def today(cls):
                return date(year, month, day)
        for module in (planning, health, server, today_router):
            monkeypatch.setattr(module, "date", FixedDate)
    return _set


@pytest.fixture
def db():
    """A 4-day Upper/Lower hypertrophy program in week 5, with two exercises per slot."""
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    session = SessionLocal()
    session.add(ProgramState(goal="hypertrophy", schedule_type="upper_lower", training_days_per_week=4,
                             current_week=5, is_cold_start=False))
    for slot in {s.key for s in DAY_TYPE_SLOTS["upper"] + DAY_TYPE_SLOTS["lower"]}:
        for n in (1, 2):
            session.add(ExerciseTemplate(template_id=f"{slot}-{n}", name=f"{slot} {n}", slot=slot, secondary_muscles=[]))
    session.commit()
    yield session
    session.close()


class FakeHevy(HevyClient):
    """The real adapter with its HTTP calls recorded instead of sent."""

    def __init__(self):
        self.workouts: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.deleted: set[str] = set()
        self.down = False

    def get_workouts(self, page=1, page_size=10):
        return {"workouts": self.workouts if page == 1 else []}

    def _put(self, path, body):
        if self.down:
            raise ValueError("Hevy 500")
        if path.split("/")[-1] in self.deleted:
            raise HevyNotFound("gone")
        self.calls.append(("PUT", body["routine"]))
        return {"routine": {"id": path.split("/")[-1]}}

    def _post(self, path, body):
        self.calls.append(("POST", body["routine"]))
        return {"routine": [{"id": f"new-{len(self.calls)}"}]}

    @property
    def titles(self):
        return [(method, routine["title"]) for method, routine in self.calls]


@pytest.fixture
def hevy(monkeypatch):
    fake = FakeHevy()
    for module in (server, today_router):
        monkeypatch.setattr(module, "HevyClient", lambda *_: fake)
    return fake


def workout(title: str, start: str, sets: dict[str, list[tuple]], notes: dict[str, str] | None = None) -> dict:
    """A completed Hevy workout: sets = {template_id: [(reps, lbs[, rpe[, set type]]), ...]}."""
    def hevy_set(reps, lbs, rpe=None, kind="normal"):
        return {"type": kind, "reps": reps, "weight_kg": lbs / 2.2046, "rpe": rpe}
    return {
        "id": f"{title}@{start}", "title": title, "start_time": start,
        "exercises": [
            {"exercise_template_id": tid, "title": tid, "notes": (notes or {}).get(tid, ""),
             "sets": [hevy_set(*d) for d in done]}
            for tid, done in sets.items()
        ],
    }


def approved_plan(db, week: int, start: date, days: dict) -> WeeklyPlan:
    """An approved week: days = {day: (type, {template_id: (sets, reps, lbs)})}. Other days are rest."""
    plan_days = []
    for dow in planning.DAYS_OF_WEEK:
        day_type, exercises = days.get(dow, ("rest", {}))
        plan_days.append({"day_of_week": dow, "type": day_type, "exercises": [
            {"slot": tid.rsplit("-", 1)[0], "exercise_template_id": tid, "name": tid,
             "sets": [{"set_number": i + 1, "reps": reps, "load_lbs": lbs} for i in range(n)]}
            for tid, (n, reps, lbs) in exercises.items()
        ]})
    plan = WeeklyPlan(week_number=week, start_date=start, goal="hypertrophy", status="approved", plan_json={
        "week_number": week, "start_date": start.isoformat(), "goal": "hypertrophy", "days": plan_days,
        "hevy_routine_ids": {dow: f"routine-{week}-{dow}" for dow in days},
    })
    db.add(plan)
    db.commit()
    return plan


def full_week(db, plan, reason="test", **overrides) -> list[dict]:
    """A prescription for every exercise on a plan: 3 x 8 @ 100 at RPE 8, except
    overrides = {day: {slot: {field: value}}}."""
    entries = []
    for item in planning.prescription_menu(db, plan)["exercises"]:
        entry = dict(day=item["day"], slot=item["slot"], template_id=item["template_id"],
                     sets=3, reps=8, load_lbs=100, target_rpe=8, reason=reason)
        entry.update(overrides.get(item["day"], {}).get(item["slot"], {}))
        entries.append(entry)
    return entries
