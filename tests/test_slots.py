"""Hinge, hamstring-curl and quad-isolation slots: limits by slot kind, optional slots, day order,
per-day picks, volume counting, the engine's suggestions inside the limits, and migration 0013."""

import importlib.util
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import text

from app.engine.classifier import classify_template
from app.engine.e1rm import Current
from app.engine.limits import Limits
from app.engine.validation import Entry, Lift, validate_week
from app.models import ExerciseHistory, ExerciseTemplate, ProgramState
from app.services import planning
from conftest import approved_plan, full_week, workout

LIMITS = Limits()
DEADLIFT = Lift(name="Deadlift (Barbell)", equipment="barbell", current=Current(285, False, 3, "flat"),
                last_top_load=245, trained=True)


def rules(goal, slot, sets, reps, load, rpe, lift=DEADLIFT):
    entry = Entry("monday", slot, "dl", dict(sets=sets, reps=reps, load_lbs=load, target_rpe=rpe, reason="from history"))
    return [e["rule"] for e in validate_week(goal, [entry], {"dl": lift}, set(), LIMITS, check_volume=False)]


# Limits by slot kind

def test_heavy_deadlift_fits_the_hinge_slot():
    """255 x 4 at RPE 9 implies an e1RM of 297.5, under 105% of 285 (299.25)."""
    assert rules("strength", "hip_hinge", 3, 4, 255, 9) == []


def test_the_e1rm_cap_still_holds_on_the_hinge_slot():
    """275 x 4 at RPE 9 implies 320.8."""
    assert rules("strength", "hip_hinge", 3, 4, 275, 9) == ["max_implied_e1rm"]


@pytest.mark.parametrize("slot", ["glute", "hamstring_curl", "quad_isolation"])
def test_isolation_slots_stay_at_six_to_twelve_under_strength(slot):
    light = Lift(name="isolation", equipment="machine", trained=True)
    assert rules("strength", slot, 3, 4, 50, 8, light) == ["rep_range"]


def test_leg_extension_passes_at_three_by_ten():
    assert rules("strength", "quad_isolation", 3, 10, 90, 9, Lift(name="Leg Extension", equipment="machine", trained=True)) == []


# Classifier

@pytest.mark.parametrize("title, primary, slot", [
    ("Deadlift (Barbell)", "glutes", "hip_hinge"),
    ("Sumo Deadlift", "glutes", "hip_hinge"),
    ("Deadlift (Trap bar)", "glutes", "hip_hinge"),
    ("Romanian Deadlift (Barbell)", "hamstrings", "hip_hinge"),
    ("Good Morning (Barbell)", "hamstrings", "hip_hinge"),
    ("Seated Leg Curl (Machine)", "hamstrings", "hamstring_curl"),
    ("Glute Ham Raise", "hamstrings", "hamstring_curl"),
    ("Leg Extension (Machine)", "quadriceps", "quad_isolation"),
    ("Single Leg Extensions", "quadriceps", "quad_isolation"),
    ("Squat (Barbell)", "quadriceps", "quad_compound"),
    ("Hip Thrust (Barbell)", "glutes", "glute"),
    ("Standing Cable Glute Kickbacks", "glutes", "glute"),
])
def test_classifier_slots(title, primary, slot):
    assert classify_template({"title": title, "primary_muscle_group": primary, "secondary_muscle_groups": []}) == slot


# Optional slots, order and supersets

SUNDAY = date(2026, 12, 13)
REQUIRED_LOWER = ["quad_compound", "hip_hinge", "calf", "core"]
DEFAULT_LOWER = ["quad_compound", "hip_hinge", "hamstring_curl", "quad_isolation", "calf", "core"]


@pytest.fixture
def draft(db, hevy, set_today):
    set_today(2026, 12, 12)
    return planning.prepare_week(db, hevy, "", "")


def picks(db, plan, lower_slots):
    menu = planning.selection_menu(db, plan)
    return {d["day_of_week"]: {s["slot"]: f"{s['slot']}-1" for s in d["slots"]
                               if d["type"] != "lower" or s["slot"] in lower_slots}
            for d in menu["days"]}


def day(plan, dow):
    return next(d for d in plan.plan_json["days"] if d["day_of_week"] == dow)


def layout(plan, dow):
    return [(e["slot"], e["superset_id"]) for e in day(plan, dow)["exercises"]]


def test_menu_marks_the_optional_slots(db, draft):
    lower = next(d for d in planning.selection_menu(db, draft)["days"] if d["type"] == "lower")
    flags = {s["slot"]: (s.get("optional", False), s.get("on_by_default")) for s in lower["slots"]}
    assert flags["hamstring_curl"] == flags["quad_isolation"] == (True, True)
    assert flags["glute"] == (True, False)
    assert flags["hip_hinge"] == (False, None)


@pytest.mark.parametrize("lower_slots", [REQUIRED_LOWER, DEFAULT_LOWER, DEFAULT_LOWER + ["glute"]])
def test_a_lower_day_passes_with_or_without_the_optional_slots(db, draft, lower_slots):
    planning.set_picks(db, draft, picks(db, draft, lower_slots))
    planning.set_prescriptions(db, draft, full_week(db, draft), "Notes.")
    assert sorted(e["slot"] for e in day(draft, "monday")["exercises"]) == sorted(lower_slots)


def test_a_required_slot_cannot_be_left_out(db, draft):
    with pytest.raises(planning.PlanningError, match="missing pick for slot hip_hinge"):
        planning.set_picks(db, draft, picks(db, draft, ["quad_compound", "calf", "core"]))


def test_default_lower_day_order_and_supersets(db, draft):
    planning.set_picks(db, draft, picks(db, draft, DEFAULT_LOWER))
    assert layout(draft, "monday") == [
        ("quad_compound", None), ("hip_hinge", None), ("hamstring_curl", 1), ("quad_isolation", 1), ("calf", 2), ("core", 2),
    ]


def test_glute_goes_solo_after_the_curl_superset_and_a_lone_half_of_a_pair_runs_solo(db, draft):
    planning.set_picks(db, draft, picks(db, draft, ["quad_compound", "hip_hinge", "hamstring_curl", "glute", "calf", "core"]))
    assert layout(draft, "monday") == [
        ("quad_compound", None), ("hip_hinge", None), ("hamstring_curl", None), ("glute", None), ("calf", 1), ("core", 1),
    ]


def test_upper_day_order_is_unchanged(db, draft):
    planning.set_picks(db, draft, picks(db, draft, DEFAULT_LOWER))
    assert layout(draft, "sunday") == [
        ("chest_compound", 1), ("vertical_pull", 1), ("shoulder_compound", 2), ("horizontal_pull", 2),
        ("tricep_isolation", 3), ("bicep", 3), ("rear_delt", None),
    ]


def test_the_order_survives_the_push_to_hevy(db, hevy, draft):
    planning.set_picks(db, draft, picks(db, draft, DEFAULT_LOWER))
    planning.set_prescriptions(db, draft, full_week(db, draft), "Notes.")
    planning.approve_and_push(db, hevy, draft, planning.plan_revision(draft))
    monday = next(r for _, r in hevy.calls if "Lower" in r["title"] and "Dec 14" in r["title"])
    assert [(e["exercise_template_id"], e["superset_id"]) for e in monday["exercises"]] == [
        ("quad_compound-1", None), ("hip_hinge-1", None), ("hamstring_curl-1", 1), ("quad_isolation-1", 1),
        ("calf-1", 2), ("core-1", 2),
    ]


# Per-day picks

def test_each_lower_day_keeps_its_own_hinge(db, set_today):
    set_today(2026, 12, 12)
    approved_plan(db, 4, date(2026, 12, 6), {
        "monday": ("lower", {"hip_hinge-1": (3, 5, 255), "hamstring_curl-1": (3, 10, 90)}),
        "thursday": ("lower", {"hip_hinge-2": (3, 8, 185)}),
    })
    last = planning.previous_picks(db)
    assert [p["template_id"] for p in last["monday"] if p["slot"] == "hip_hinge"] == ["hip_hinge-1"]
    assert [p["template_id"] for p in last["thursday"] if p["slot"] == "hip_hinge"] == ["hip_hinge-2"]


def test_last_weeks_picks_show_an_exercise_under_its_current_slot(db, set_today):
    """A deadlift planned in the glute slot before migration 0013 shows up where it can be picked now."""
    set_today(2026, 12, 12)
    db.add(ExerciseTemplate(template_id="dl", name="Deadlift (Barbell)", slot="hip_hinge", secondary_muscles=[]))
    plan = approved_plan(db, 4, date(2026, 12, 6), {"monday": ("lower", {"glute-1": (3, 6, 225)})})
    plan.plan_json["days"][1]["exercises"][0].update(exercise_template_id="dl", name="Deadlift (Barbell)")
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(plan, "plan_json")
    db.commit()
    assert planning.previous_picks(db)["monday"] == [{"slot": "hip_hinge", "name": "Deadlift (Barbell)", "template_id": "dl"}]


def test_the_card_compares_each_day_with_the_same_lift_last_week(db, hevy, set_today):
    """Last week: Monday hinge 3 x 6 @ 255, Thursday hinge (a different lift) 3 x 8 @ 185. This week the same
    lifts on the same days, each 5 lbs heavier: both read "up", neither against the other's numbers."""
    set_today(2026, 12, 12)
    approved_plan(db, 4, date(2026, 12, 6), {
        "monday": ("lower", {"hip_hinge-1": (3, 6, 255)}),
        "thursday": ("lower", {"hip_hinge-2": (3, 8, 185)}),
    })
    plan = planning.prepare_week(db, hevy, "", "")
    chosen = picks(db, plan, REQUIRED_LOWER)
    chosen["thursday"]["hip_hinge"] = "hip_hinge-2"
    planning.set_picks(db, plan, chosen)
    week = full_week(db, plan, reason="compared to hip_hinge 1",
                     monday={"hip_hinge": dict(reps=6, load_lbs=260)}, thursday={"hip_hinge": dict(reps=8, load_lbs=190)})
    planning.set_prescriptions(db, plan, week, None)
    hinge = {d["day_of_week"]: next(e for e in d["exercises"] if e["slot"] == "hip_hinge")
             for d in planning.plan_view(db, plan)["days"] if d["type"] == "lower"}
    assert hinge["monday"]["action"] == hinge["thursday"]["action"] == "up"


# Weekly volume

def volume_rules(*slots_and_sets):
    entries = [Entry(f"day{i}", slot, f"t{i}", dict(sets=n, reps=10, load_lbs=0, target_rpe=8, reason="x"))
               for i, (slot, n) in enumerate(slots_and_sets)]
    lifts = {e.template_id: Lift(name=e.template_id) for e in entries}
    return [(e["slot"], e["submitted"]) for e in validate_week("hypertrophy", entries, lifts, set(), LIMITS)
            if e["rule"] == "weekly_sets"]


def test_hinges_count_toward_hamstrings_and_glutes():
    """Glute slot off: two hinge days of 3 sets give glutes 6, inside 3-20."""
    assert volume_rules(("hip_hinge", 3), ("hip_hinge", 3), ("hamstring_curl", 3), ("hamstring_curl", 3)) == []
    assert volume_rules(("hip_hinge", 1), ("hamstring_curl", 3)) == [("glutes", 1)]


def test_default_week_stays_under_every_weekly_max():
    """Two lower days at the 5-set maximum on every slot: hamstrings and quads land on 20, not over."""
    lower = [("quad_compound", 5), ("hip_hinge", 5), ("hamstring_curl", 5), ("quad_isolation", 5), ("calf", 5), ("core", 5)]
    assert volume_rules(*(lower * 2)) == []


# The engine's suggestion, inside every limit

def test_engine_suggestions_pass_the_full_validator(db, hevy, set_today):
    db.query(ProgramState).one().goal = "strength"
    db.query(ExerciseTemplate).filter_by(template_id="hip_hinge-1").one().equipment = "barbell"
    db.commit()
    approved_plan(db, 3, date(2026, 11, 29), {})  # sessions are numbered by the approved week they fall in
    approved_plan(db, 4, date(2026, 12, 6), {})
    for week, start in ((3, "2026-11-30T17:00:00Z"), (4, "2026-12-07T17:00:00Z")):
        hevy.workouts.append(workout(f"W{week} Lower", start, {
            "hip_hinge-1": [(5, 265, 8)] * 3,
            "quad_compound-1": [(6, 225, 9)] * 3,
            "hamstring_curl-1": [(10, 90)] * 3,   # no RPE: reads as to failure, so +1 rep needs a lighter load
            "glute-1": [(4, 135)] * 3,            # under the isolation range: repriced
            "chest_compound-1": [(8, 150)] * 3,
        }))
    set_today(2026, 12, 12)
    plan = planning.prepare_week(db, hevy, "", "")
    planning.set_picks(db, plan, picks(db, plan, DEFAULT_LOWER + ["glute"]))

    entries, fitted = [], []
    for item in planning.prescription_menu(db, plan)["exercises"]:
        engine = item.get("engine_suggestion")
        if engine:
            rx = {k: engine[k] for k in ("sets", "reps", "load_lbs", "target_rpe")}
            reason = engine["reason"]
            fitted.append(reason)
        else:
            rx = dict(sets=3, reps=item["limits"]["reps"][0], load_lbs=100, target_rpe=8)
            reason = "compared to hip_hinge 1"
        entries.append(dict(day=item["day"], slot=item["slot"], template_id=item["template_id"], reason=reason, **rx))
    planning.set_prescriptions(db, plan, entries, "Engine week.")  # raises if any limit fails
    assert len(fitted) == 10  # 5 lifts with history, on both of their days
    assert any("implied e1RM cap" in r for r in fitted)


# Migration 0013

def test_migration_moves_every_row_and_the_downgrade_puts_each_back(db):
    path = Path(__file__).parent.parent / "alembic" / "versions" / "0013_hinge_curl_extension_slots.py"
    spec = importlib.util.spec_from_file_location("migration_0013", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    db.add_all([
        ExerciseTemplate(template_id="dl", name="Deadlift (Barbell)", slot="glute", secondary_muscles=[]),
        ExerciseTemplate(template_id="sumo", name="Sumo Deadlift", slot="glute", secondary_muscles=[]),
        ExerciseTemplate(template_id="thrust", name="Hip Thrust (Barbell)", slot="glute", secondary_muscles=[]),
        ExerciseTemplate(template_id="rdl", name="Romanian Deadlift (Barbell)", slot="hip_hinge", secondary_muscles=[]),
        ExerciseTemplate(template_id="curl", name="Seated Leg Curl (Machine)", slot="hip_hinge", secondary_muscles=[]),
        ExerciseTemplate(template_id="ghr", name="Glute Ham Raise", slot="hip_hinge", secondary_muscles=[]),
        ExerciseTemplate(template_id="ext", name="Leg Extension (Machine)", slot="quad_compound", secondary_muscles=[]),
        ExerciseTemplate(template_id="squat", name="Squat (Barbell)", slot="quad_compound", secondary_muscles=[]),
    ])
    for tid, slot in (("dl", "glute"), ("dl", "glute"), ("curl", "hip_hinge"), ("squat", "quad_compound"), ("rdl", "hip_hinge")):
        db.add(ExerciseHistory(exercise_template_id=tid, exercise_name=tid, slot=slot, workout_date=date(2026, 12, 1),
                               week_number=1, sets_data=[]))
    db.commit()

    def slots():
        db.expire_all()
        return ({t.template_id: t.slot for t in db.query(ExerciseTemplate)},
                sorted((h.id, h.slot) for h in db.query(ExerciseHistory)))

    before = slots()
    conn = db.connection()
    migration.move(conn)
    db.commit()
    templates, history = slots()
    assert {tid: templates[tid] for tid in ("dl", "sumo", "thrust", "rdl", "curl", "ghr", "ext", "squat")} == {
        "dl": "hip_hinge", "sumo": "hip_hinge", "thrust": "glute", "rdl": "hip_hinge",
        "curl": "hamstring_curl", "ghr": "hamstring_curl", "ext": "quad_isolation", "squat": "quad_compound",
    }
    assert [s for _, s in history] == ["hip_hinge", "hip_hinge", "hamstring_curl", "quad_compound", "hip_hinge"]

    migration.restore(db.connection())
    db.commit()
    assert slots() == before
    with pytest.raises(Exception):
        db.execute(text("SELECT 1 FROM slot_moves_0013"))
    db.rollback()
