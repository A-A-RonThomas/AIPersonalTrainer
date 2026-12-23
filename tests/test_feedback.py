"""Each prescription is kept with its evidence, linked to what was actually done, and fed back."""

from datetime import date

import pytest

from app.models import ExerciseHistory, Prescription
from app.services import planning
from conftest import full_week, workout

REASON = "compared to chest_compound 1"


@pytest.fixture
def draft(db, hevy, set_today):
    """Week 5 from Sunday Dec 13. Bench was 3 x 8 @ 100 at RPE 8 the week before (e1RM 133.3)."""
    set_today(2026, 12, 12)
    db.add(ExerciseHistory(exercise_template_id="chest_compound-1", exercise_name="chest_compound 1", slot="chest_compound",
                           workout_date=date(2026, 12, 7), week_number=4,
                           sets_data=[{"reps": 8, "load_lbs": 100, "completed": True, "set_type": "normal", "rpe": 8}] * 3))
    db.commit()
    plan = planning.prepare_week(db, hevy, "", "")
    menu = planning.selection_menu(db, plan)
    planning.set_picks(db, plan, {d["day_of_week"]: {s["slot"]: s["options"][0]["template_id"] for s in d["slots"]} for d in menu["days"]})
    return plan


def finalize(db, plan, **overrides):
    return planning.set_prescriptions(db, plan, full_week(db, plan, reason=REASON, **overrides), None)


def bench(db, day="sunday"):
    return db.query(Prescription).filter_by(slot="chest_compound", day_of_week=day).one()


def test_each_prescription_is_kept_with_its_evidence_and_the_engines_suggestion(db, draft):
    finalize(db, draft)
    rows = db.query(Prescription).filter_by(plan_id=draft.id).all()
    assert len(rows) == sum(len(d["exercises"]) for d in planning.lifting_days(draft.plan_json))
    rx = bench(db)
    assert (rx.sets, rx.reps, rx.load_lbs, rx.target_rpe, rx.reason) == (3, 8, 100, 8, REASON)
    assert rx.evidence["e1rm"]["current"] == 133.3 and rx.evidence["sessions"][0]["done"].startswith("8x100 @8")
    assert rx.engine_suggestion["reps"] == 9 and rx.engine_suggestion["load_lbs"] == 100
    assert rx.rx_id == planning.prescription_of(
        next(e for e in draft.plan_json["days"][0]["exercises"] if e["slot"] == "chest_compound"))["id"]


def test_records_follow_edits(db, hevy, draft):
    finalize(db, draft)
    first = bench(db).rx_id
    finalize(db, draft)                                                     # unchanged: same record
    assert bench(db).rx_id == first
    finalize(db, draft, sunday={"chest_compound": dict(reps=7)})           # changed: a new one
    assert bench(db).rx_id != first and bench(db).reps == 7
    planning.move_workout(db, draft, "sunday", "tuesday")                  # moved: same record, new day
    assert bench(db, "tuesday").reps == 7
    planning.swap_exercise(db, draft, "tuesday", "chest_compound", "chest_compound-2")   # swapped out: dropped
    assert not db.query(Prescription).filter_by(day_of_week="tuesday", slot="chest_compound").count()
    planning.prepare_week(db, hevy, "", "")                                # draft replaced: all dropped
    assert not db.query(Prescription).filter_by(plan_id=draft.id).count()


def sync_session(db, hevy, plan, sets, start="2026-12-13T17:00:00+00:00", title=None):
    hevy.workouts = [workout(title or f"W{plan.week_number} Upper — Dec 13", start, {"chest_compound-1": sets})]
    planning.sync_recent_workouts(db, hevy)
    return bench(db).outcome


@pytest.fixture
def pushed(db, hevy, draft, set_today):
    finalize(db, draft)
    planning.approve_and_push(db, hevy, draft, planning.plan_revision(draft))
    set_today(2026, 12, 19)
    return draft


def test_a_hit_session_records_rpe_against_target_and_the_e1rm_change(db, hevy, pushed):
    outcome = sync_session(db, hevy, pushed, [(9, 100, 8), (8, 100, 8.5), (8, 100, 9)])
    assert outcome == {"date": "2026-12-13", "done": "9x100 @8, 8x100 @8.5, 8x100 @9", "status": "hit",
                       "actual_rpe": 8.5, "rpe_vs_target": 0.5, "session_e1rm": 136.7, "e1rm_change": 3.4}


@pytest.mark.parametrize("sets, status, extra", [
    ([(8, 100), (7, 100), (6, 100)], "missed", {"sets_short": 2, "actual_rpe": None}),
    ([(8, 100), (8, 100)], "missed", {"sets_short": 1}),
    ([(8, 110)] * 3, "different_load", {}),
    ([(10, 45, None, "warmup"), (8, 100), (8, 100), (8, 100)], "hit", {}),   # warm-ups don't count
])
def test_missed_and_off_plan_sessions(db, hevy, pushed, sets, status, extra):
    outcome = sync_session(db, hevy, pushed, sets)
    assert outcome["status"] == status and extra.items() <= outcome.items()


def test_a_lighter_day_and_a_session_never_done(db, hevy, pushed):
    assert sync_session(db, hevy, pushed, [(8, 100)] * 2, title=f"W{pushed.week_number} Upper (light) — Dec 13")["status"] == "lighter_day"
    hevy.workouts = []
    db.query(ExerciseHistory).filter_by(week_number=pushed.week_number).delete()
    planning.sync_recent_workouts(db, hevy)
    assert bench(db).outcome == {"status": "not_logged"}          # Sunday was 6 days ago
    assert bench(db, "wednesday").outcome == {"status": "not_logged"}


def test_drafts_get_no_outcome(db, hevy, draft, set_today):
    finalize(db, draft)
    set_today(2026, 12, 19)
    sync_session(db, hevy, draft, [(8, 100)] * 3)
    assert bench(db).outcome is None


def test_the_next_week_sees_what_happened(db, hevy, pushed, set_today):
    sync_session(db, hevy, pushed, [(8, 100, 8), (8, 100, 8), (7, 100, 9.5)])
    set_today(2026, 12, 19)
    nxt = planning.prepare_week(db, hevy, "", "")
    past = planning.exercise_evidence(db, nxt)["chest_compound-1"]["past_prescriptions"]
    assert [p["planned_for"] for p in past] == ["2026-12-16", "2026-12-13"]  # Wednesday's and Sunday's bench, newest first
    wednesday, sunday = past
    assert sunday["prescribed"] == "3x8 @ 100, RPE 8" and sunday["reason"] == REASON and sunday["engine"] == "3x9 @ 100"
    assert sunday["outcome"]["status"] == "missed" and sunday["outcome"]["rpe_vs_target"] == 0.5
    assert wednesday["outcome"] == {"status": "not_logged"}
