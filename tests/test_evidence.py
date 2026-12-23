"""What the sync keeps from Hevy, and the per-exercise evidence prepare_week hands Claude."""

from datetime import date

from app.models import ExerciseHistory, ExerciseTemplate
from app.services import planning
from conftest import approved_plan, workout

WED = "2026-12-16T17:00:00+00:00"


def test_sync_keeps_set_type_rpe_and_notes(db, hevy, set_today):
    set_today(2026, 12, 19)
    hevy.workouts = [workout("Lift", WED, {"chest_compound-1": [(10, 95, None, "warmup"), (8, 185, 8), (7, 185)]},
                             notes={"chest_compound-1": "left shoulder twinged"})]
    planning.sync_recent_workouts(db, hevy)
    row = db.query(ExerciseHistory).one()
    assert [(s["set_type"], s["rpe"]) for s in row.sets_data] == [("warmup", None), ("normal", 8), ("normal", None)]
    assert row.notes == "left shoulder twinged"
    assert planning.done_text(row.sets_data) == "8x185 @8, 7x185"


def test_history_from_before_rpe_was_kept_is_backfilled_once(db, hevy, set_today):
    set_today(2026, 12, 19)
    old = workout("Lift", "2026-06-03T17:00:00+00:00", {"bicep-1": [(10, 50, 9)]})  # older than any sync window
    gone = ExerciseHistory(exercise_template_id="bicep-2", exercise_name="b", slot="bicep", workout_date=date(2026, 5, 1),
                           week_number=0, hevy_workout_id="deleted-in-hevy",
                           sets_data=[{"reps": 10, "load_lbs": 40, "completed": True}])
    db.add_all([gone, ExerciseHistory(exercise_template_id="bicep-1", exercise_name="b", slot="bicep",
                                      workout_date=date(2026, 6, 3), week_number=0, hevy_workout_id=old["id"],
                                      sets_data=[{"reps": 10, "load_lbs": 50, "completed": True}])])
    db.commit()
    hevy.workouts = [old]
    assert planning.needs_backfill(db)
    planning.prepare_week(db, hevy, "", "")
    rows = {r.exercise_template_id: r.sets_data for r in db.query(ExerciseHistory)}
    assert rows["bicep-1"][0]["rpe"] == 9
    assert rows["bicep-2"][0] == {"reps": 10, "load_lbs": 40, "completed": True, "set_type": "normal", "rpe": None}
    assert not planning.needs_backfill(db)


def test_evidence_for_each_option(db, hevy, set_today):
    set_today(2026, 12, 19)
    db.query(ExerciseTemplate).filter_by(template_id="core-1").update({"equipment": "none"})
    approved_plan(db, 4, date(2026, 12, 13), {"wednesday": ("upper", {"chest_compound-1": (3, 7, 185)})})
    hevy.workouts = [
        workout("W4 Upper — Dec 16", WED, {"chest_compound-1": [(10, 95, None, "warmup"), (7, 185, 8), (7, 185, 8.5), (5, 185)],
                                           "core-1": [(12, 0)]}, notes={"chest_compound-1": "last set brutal"}),
        workout("Lift", "2026-12-09T17:00:00+00:00", {"chest_compound-1": [(8, 175, 8)] * 3}),
        workout("Lift", "2026-12-02T17:00:00+00:00", {"chest_compound-1": [(8, 170, 8)] * 3}),
    ]
    plan = planning.prepare_week(db, hevy, "", "")
    evidence = planning.exercise_evidence(db, plan)

    bench = evidence["chest_compound-1"]
    assert bench["sessions"][0] == {
        "date": "2026-12-16", "done": "7x185 @8, 7x185 @8.5, 5x185", "planned": "3x7 @ 185",
        "e1rm": 240.5, "note": "last set brutal",  # 185 x 7 @ 8; the 95 lb warm-up doesn't count
    }
    assert bench["e1rm"] == {"current": 233.3, "confidence": "normal", "trend": "unknown", "sessions_used": 3}
    assert bench["engine_suggestion"]["reference_only"] is True
    assert evidence["core-1"]["e1rm"] == {"current": None, "why": "bodyweight"}
    assert "bicep-1" not in evidence  # no history: the slot menu still lists it
    assert hevy.calls == []
