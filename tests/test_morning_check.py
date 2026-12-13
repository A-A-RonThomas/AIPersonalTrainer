"""Recovery after one night, and the lighter version of a day."""

from datetime import date

import pytest

from app.garmin.adapter import GarminClient, GarminError
from app.models import ExerciseHistory
from app.services import health, planning
from app.services.planning import PlanningError
from conftest import approved_plan, workout


def night(hrv=50, sleep=7.5, hr=55):
    return {"hrv_ms": hrv, "sleep_hours": sleep, "resting_hr": hr}


@pytest.mark.parametrize("last_night, status", [
    (night(), "normal"),
    (night(hrv=45), "normal"),  # ordinary night-to-night noise
    (night(hrv=40), "mixed"),
    (night(sleep=6.4), "mixed"),
    (night(hr=60), "mixed"),
    (night(hrv=40, sleep=5), "low"),
    (night(hrv=None, sleep=None, hr=70), "unknown"),  # watch not synced yet
])
def test_last_night_is_judged_against_the_users_own_normal(last_night, status):
    assert health.summarize_last_night([night()] * 28 + [last_night])["status"] == status


def test_garmin_problems_never_stop_planning(monkeypatch):
    def broken(*_args):
        raise GarminError("expired key")
    monkeypatch.setattr(GarminClient, "daily", broken)
    assert health.recovery_for_plan("Me") == {"status": "unavailable", "reason": "expired key"}
    assert health.recovery_for_plan("Someone else")["reason"] != "expired key"  # never read for another person


@pytest.fixture
def week(db):
    return approved_plan(db, 4, date(2026, 12, 13), {
        "sunday": ("upper", {"chest_compound-1": (3, 8, 150), "bicep-1": (2, 10, 50), "rear_delt-1": (1, 10, 40)}),
        "monday": ("lower", {"calf-1": (3, 10, 200)}),
    })


def switch(db, hevy, plan, eased=True):
    return planning.set_day_eased(db, hevy, plan, "sunday", eased, planning.plan_revision(plan))


def prescribed(plan, day="sunday"):
    exercises = next(d for d in plan.plan_json["days"] if d["day_of_week"] == day)["exercises"]
    return [(len(e["sets"]), e["sets"][0]["reps"], e["sets"][0]["load_lbs"]) for e in exercises]


def test_lighter_drops_a_set_on_that_day_only_and_can_be_undone(db, hevy, week):
    full = prescribed(week)
    switch(db, hevy, week)
    assert prescribed(week) == [(2, 8, 150), (1, 10, 50), (1, 10, 40)]
    assert prescribed(week, "monday") == [(3, 10, 200)]
    switch(db, hevy, week, eased=False)
    assert prescribed(week) == full
    assert hevy.titles == [("PUT", "W4 Upper (light) — Dec 13"), ("PUT", "W4 Upper — Dec 13")]


def test_nothing_changes_here_when_hevy_fails(db, hevy, week):
    full = prescribed(week)
    hevy.down = True
    with pytest.raises(PlanningError, match="nothing changed"):
        switch(db, hevy, week)
    db.expire_all()
    assert prescribed(week) == full


def test_easing_is_refused_from_a_stale_page(db, hevy, week):
    with pytest.raises(PlanningError, match="out of date"):
        planning.set_day_eased(db, hevy, week, "sunday", True, "stale")
    assert hevy.calls == []


@pytest.mark.parametrize("title, sets_next", [("W4 Upper (light) — Dec 13", 3), ("W4 Upper — Dec 13", 2)])
def test_a_light_session_does_not_count_for_progression(db, hevy, week, set_today, title, sets_next):
    """If it did, the set left out on a bad day would be gone for good."""
    set_today(2026, 12, 19)
    db.add(ExerciseHistory(exercise_template_id="chest_compound-1", exercise_name="bench", slot="chest_compound",
                           workout_date=date(2026, 12, 7), week_number=3,
                           sets_data=[{"reps": 7, "load_lbs": 150, "completed": True}] * 3))
    db.commit()
    hevy.workouts = [workout(title, "2026-12-13T17:00:00+00:00", {"chest_compound-1": [(8, 150)] * 2})]
    planning.sync_recent_workouts(db, hevy)
    context = planning.EvalContext(db, {"week_number": 5, "goal": "hypertrophy"})
    assert context.decision("chest_compound-1", "chest_compound").new_sets == sets_next
