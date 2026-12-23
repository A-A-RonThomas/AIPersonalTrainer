"""The hard limits on Claude's prescriptions."""

import asyncio
import json
from datetime import date, timedelta

import pytest

from app.engine.e1rm import current_e1rm, session_e1rm
from app.engine.limits import Limits, load_limits
from app.engine.validation import Entry, Lift, scan_pain, validate_week
from app.models import ExerciseHistory, ExerciseTemplate, ProgramState
from app.services import planning
from app.services.planning import PlanningError, PrescriptionError

LIMITS = Limits()
INCLINE = [(8, 155), (7, 155), (10, 145)]  # newest first, no RPE logged


def history(*sessions, equipment="barbell", name="Incline Bench Press (Barbell)"):
    est = [session_e1rm([{"reps": r, "load_lbs": lbs, "rpe": None}]) for r, lbs in sessions]
    return Lift(name=name, equipment=equipment, current=current_e1rm(est), last_top_load=sessions[0][1], trained=True)


def entry(slot="chest_compound", tid="incline", day="sunday", sets=3, reps=4, load=165, rpe=8.5, reason="from history", legacy=False):
    return Entry(day, slot, tid, dict(sets=sets, reps=reps, load_lbs=load, target_rpe=rpe, reason=reason), legacy)


def rules(goal, *entries, lifts=None, pain=(), volume=False, limits=LIMITS):
    lifts = {"incline": history(*INCLINE), **(lifts or {})}
    errors = validate_week(goal, list(entries), lifts, set(pain), limits, check_volume=volume)
    assert all(set(e) == {"day", "slot", "rule", "submitted", "allowed", "message"} for e in errors)
    return [e["rule"] for e in errors]


# Per exercise

def test_incline_bench_e1rm_limit():
    """145x10, 155x7, 155x8 is a current e1RM of 193.3; 105% is 203."""
    assert rules("strength", entry(load=165, rpe=8.5)) == []
    assert rules("strength", entry(load=185, rpe=8)) == ["max_implied_e1rm"]


def test_a_rep_range_change_can_carry_a_heavier_load():
    """8 reps at 155 to 4 reps at 165: the load jumps 6.5%, but the implied e1RM (198) stays under 203."""
    assert rules("strength", entry(load=165, rpe=8)) == []


def test_the_e1rm_rejection_says_what_would_pass():
    errors = validate_week("strength", [entry(load=185, rpe=8)], {"incline": history(*INCLINE)}, set(), LIMITS, check_volume=False)
    assert errors[0]["allowed"] == 203.0 and "up to 165 lbs" in errors[0]["message"]


@pytest.mark.parametrize("goal, slot, reps, ok", [
    ("strength", "chest_compound", 7, False), ("strength", "bicep", 10, True), ("strength", "bicep", 4, False),
    ("hypertrophy", "chest_compound", 12, True), ("hypertrophy", "calf", 15, True), ("endurance", "core", 11, False),
])
def test_reps_fit_the_goal_and_slot_kind(goal, slot, reps, ok):
    lifts = {"x": Lift(name="x", trained=True)}
    assert ("rep_range" not in rules(goal, entry(slot=slot, tid="x", sets=3, reps=reps, load=50, rpe=8), lifts=lifts)) is ok


@pytest.mark.parametrize("goal, sets, ok", [("strength", 2, False), ("strength", 5, True), ("hypertrophy", 5, False), ("endurance", 2, True)])
def test_sets_fit_the_goal(goal, sets, ok):
    lifts = {"x": Lift(name="x", trained=True)}
    reps = LIMITS.reps(goal, "bicep")[0]
    assert ("set_range" not in rules(goal, entry(slot="bicep", tid="x", sets=sets, reps=reps, load=50, rpe=8), lifts=lifts)) is ok


def test_target_rpe_tops_out_at_9_on_compounds_and_10_on_isolation():
    assert rules("strength", entry(load=150, rpe=9.5)) == ["max_target_rpe"]
    lifts = {"x": Lift(name="x", trained=True)}
    assert rules("strength", entry(slot="bicep", tid="x", reps=8, load=50, rpe=10), lifts=lifts) == []


def test_loads_follow_the_equipment():
    assert rules("strength", entry(load=162.5, rpe=7)) == ["load_increment"]
    new_bar = Lift(name="Front Squat (Barbell)", equipment="barbell", trained=True)
    assert rules("strength", entry(slot="quad_compound", tid="fs", load=35, rpe=7), lifts={"fs": new_bar}) == ["barbell_min"]
    fine = Limits(load_increments={"default": 5, "dumbbell": 2.5})
    db_lift = {"db": Lift(name="Incline DB Press", equipment="dumbbell", trained=True)}
    assert rules("hypertrophy", entry(tid="db", reps=8, load=52.5, rpe=8), lifts=db_lift, limits=fine) == []


def test_endurance_never_adds_weight():
    lift = {"row": Lift(name="Row", trained=True, last_top_load=135)}
    assert rules("endurance", entry(slot="horizontal_pull", tid="row", reps=12, load=140, rpe=7), lifts=lift) == ["endurance_load"]
    assert rules("endurance", entry(slot="horizontal_pull", tid="row", reps=12, load=135, rpe=7), lifts=lift) == []


def test_a_pain_flag_blocks_an_increase():
    flagged = dict(pain={"chest_compound"})
    assert rules("strength", entry(load=160, rpe=8), **flagged) == ["pain"]                  # heavier than 155
    assert rules("hypertrophy", entry(load=155, reps=8, rpe=9), **flagged) == ["pain"]      # same load, implied e1RM up
    assert rules("strength", entry(load=155, reps=4, rpe=7), **flagged) == []                # held back


def test_a_new_lift_names_what_its_load_came_from():
    new = {"ohp": Lift(name="Seated Overhead Press (Dumbbell)", equipment="dumbbell")}
    e = dict(slot="shoulder_compound", tid="ohp", reps=5, load=50, rpe=7)
    assert rules("strength", entry(**e, reason="looks about right"), lifts=new) == ["no_history_reason"]
    assert rules("strength", entry(**e, reason="about 30% of incline bench 155 x 8"), lifts=new) == []
    assert rules("strength", entry(**{**e, "load": 0}, reason="bodyweight"), lifts=new) == []


def test_weekly_sets_per_muscle_group():
    lifts = {"fly": Lift(name="Cable Fly", trained=True)}
    two = [entry(sets=1, reps=4, load=150, rpe=7), entry(slot="chest_isolation", tid="fly", sets=1, reps=8, load=30, rpe=8)]
    assert rules("strength", *two, lifts=lifts, volume=True).count("weekly_sets") == 1
    many = [entry(day=d, sets=5, reps=4, load=150, rpe=7) for d in ("sunday", "monday", "tuesday", "wednesday", "thursday")]
    errors = validate_week("strength", many, {"incline": history(*INCLINE)}, set(), LIMITS)
    assert [(e["day"], e["slot"], e["submitted"]) for e in errors] == [("week", "chest", 25)]


def test_weeks_from_before_claude_prescribed_only_count_toward_volume():
    assert rules("strength", entry(sets=3, reps=7, load=185, rpe=8, legacy=True)) == []


def test_limits_can_be_overridden_from_a_file(tmp_path):
    path = tmp_path / "limits.json"
    path.write_text(json.dumps({"weekly_sets_per_muscle": [4, 18], "max_e1rm_ratio": 1.03}))
    assert load_limits(str(path)).weekly_sets_per_muscle == [4, 18] and load_limits(str(path)).max_e1rm_ratio == 1.03
    path.write_text(json.dumps({"max_load_jump": 10}))
    with pytest.raises(ValueError, match="Unknown limit"):
        load_limits(str(path))


def test_pain_notes_flag_the_lift_and_the_body_part():
    flags = scan_pain("Left shoulder twinged on incline. Legs felt great", {"curl": "elbow hurts", "row": "last set brutal"},
                      {"inc": ("Incline Bench Press (Barbell)", "chest_compound"), "sq": ("Squat (Barbell)", "quad_compound")},
                      LIMITS.pain_words)
    assert {"inc", "curl", "shoulder_compound", "rear_delt"} <= set(flags)
    assert not {"sq", "row", "quad_compound"} & set(flags)


# Through the planning service

SUNDAY = date(2026, 12, 13)


@pytest.fixture
def strength_draft(db, hevy, set_today):
    """A strength week with incline bench history; every exercise picked."""
    set_today(2026, 12, 12)
    db.query(ProgramState).update({"goal": "strength"})
    db.query(ExerciseTemplate).filter_by(template_id="chest_compound-1").update({"name": "Incline Bench Press (Barbell)", "equipment": "barbell"})
    for i, (reps, lbs) in enumerate(reversed(INCLINE)):
        db.add(ExerciseHistory(exercise_template_id="chest_compound-1", exercise_name="Incline Bench Press (Barbell)",
                               slot="chest_compound", workout_date=date(2026, 11, 20) + timedelta(weeks=i), week_number=2 + i,
                               sets_data=[{"reps": reps, "load_lbs": lbs, "completed": True, "set_type": "normal", "rpe": None}] * 3))
    db.commit()
    return lambda notes="": _pick(db, planning.prepare_week(db, hevy, notes, ""))


def _pick(db, plan):
    """Every slot's "-1" exercise, so incline bench is the chest pick. Not menu order: menus sort by
    name, and Postgres and SQLite sort "Incline..." and "chest_compound 2" differently."""
    menu = planning.selection_menu(db, plan)
    planning.set_picks(db, plan, {d["day_of_week"]: {s["slot"]: f"{s['slot']}-1" for s in d["slots"]} for d in menu["days"]})
    return plan


def valid_week(db, plan, **bench):
    """Bottom of each exercise's limits at 100 lbs, RPE 7, bench overridden; new lifts compared to incline bench."""
    entries = []
    for item in planning.prescription_menu(db, plan)["exercises"]:
        lim = item["limits"]
        e = dict(day=item["day"], slot=item["slot"], template_id=item["template_id"], sets=lim["sets"][0],
                 reps=lim["reps"][0], load_lbs=100, target_rpe=7, reason="worked out from incline bench")
        if item["template_id"] == "chest_compound-1":
            e.update(bench)
        entries.append(e)
    return entries


def test_incline_bench_through_finalize(db, strength_draft):
    plan = strength_draft()
    planning.set_prescriptions(db, plan, valid_week(db, plan, sets=3, reps=4, load_lbs=165, target_rpe=8.5), None)
    with pytest.raises(PrescriptionError) as rejected:
        planning.set_prescriptions(db, plan, valid_week(db, plan, sets=3, reps=4, load_lbs=185, target_rpe=8), None)
    assert {(e["slot"], e["rule"]) for e in rejected.value.errors} == {("chest_compound", "max_implied_e1rm")}
    db.refresh(plan)
    assert {s["load_lbs"] for d in plan.plan_json["days"] for e in d["exercises"] if e["slot"] == "chest_compound" for s in e["sets"]} == {165}


def test_an_invalid_week_returns_limit_and_shape_errors_together_and_saves_nothing(db, strength_draft):
    plan = strength_draft()
    week = valid_week(db, plan, sets=3, reps=7, load_lbs=185, target_rpe=9.5)
    week = [e for e in week if e["slot"] != "calf"] + [{**week[0], "reason": ""}]
    with pytest.raises(PrescriptionError) as rejected:
        planning.set_prescriptions(db, plan, week, "notes")
    found = {e["rule"] for e in rejected.value.errors}
    assert {"rep_range", "max_target_rpe", "max_implied_e1rm", "missing", "duplicate"} <= found
    db.refresh(plan)
    assert plan.trainer_notes is None and plan.plan_json["_generation"]["stage"] == "prescribe"
    assert not any(e.get("_prescription") for d in plan.plan_json["days"] for e in d["exercises"])


def test_a_pain_note_blocks_an_increase_and_claude_cannot_lift_it(db, strength_draft):
    plan = strength_draft("Left shoulder twinged on incline last week")
    heavier = valid_week(db, plan, sets=3, reps=4, load_lbs=160, target_rpe=7)
    for flags in (None, []):
        with pytest.raises(PrescriptionError) as rejected:
            planning.set_prescriptions(db, plan, heavier, None, flags)
        assert {e["rule"] for e in rejected.value.errors} == {"pain"}
    planning.set_prescriptions(db, plan, valid_week(db, plan, sets=3, reps=4, load_lbs=145, target_rpe=7), None)
    card = planning.plan_view(db, plan)
    assert all(e["pain"] for d in card["days"] for e in d["exercises"] if e["slot"] == "chest_compound")


def test_claude_can_flag_pain_itself(db, strength_draft):
    plan = strength_draft()
    week = valid_week(db, plan, sets=3, reps=4, load_lbs=160, target_rpe=7)
    with pytest.raises(PrescriptionError) as rejected:
        planning.set_prescriptions(db, plan, week, None, ["chest_compound", "not-a-slot"])
    assert {e["rule"] for e in rejected.value.errors} == {"pain", "unknown_pain_flag"}


def test_changing_the_goal_after_planning_blocks_the_push(db, hevy, strength_draft):
    plan = strength_draft()
    planning.set_prescriptions(db, plan, valid_week(db, plan, sets=3, reps=4, load_lbs=165, target_rpe=8.5), None)
    db.query(ProgramState).update({"goal": "hypertrophy"})
    db.commit()
    with pytest.raises(PlanningError, match="goal changed to hypertrophy"):
        planning.approve_and_push(db, hevy, plan, planning.plan_revision(plan))
    assert hevy.calls == [] and plan.status == "draft"


def test_no_tool_the_model_can_call_writes_to_hevy(db, hevy, set_today, monkeypatch):
    """Walk every model-visible tool over a finished week; nothing reaches Hevy and the week stays a draft."""
    from test_access import text, with_client
    from app.services import health
    set_today(2026, 12, 12)
    monkeypatch.setattr(health, "recovery_for_plan", lambda _: {"status": "normal"})
    monkeypatch.setattr(health, "recovery_last_night", lambda _: {"status": "normal"})
    monkeypatch.setattr(health, "daily_health", lambda *_: {"days": []})

    async def run(client):
        tools = {t.name for t in (await client.list_tools()).tools
                 if ((t.meta or {}).get("ui") or {}).get("visibility") != ["app"]}
        menu = json.loads(text(await client.call_tool("prepare_week", {})))
        pid = menu["plan_id"]
        picks = {d["day_of_week"]: {s["slot"]: s["options"][0]["template_id"] for s in d["slots"]} for d in menu["days"]}
        chosen = json.loads(text(await client.call_tool("choose_exercises", {"plan_id": pid, "picks": picks})))
        week = [dict(day=i["day"], slot=i["slot"], template_id=i["template_id"], sets=i["limits"]["sets"][0],
                     reps=i["limits"]["reps"][0], load_lbs=50, target_rpe=7, reason="test") for i in chosen["exercises"]]
        calls = {
            "finalize_week": {"plan_id": pid, "prescriptions": week},
            "get_coaching_menu": {"plan_id": pid}, "show_week": {"plan_id": pid}, "list_plans": {},
            "list_slot_options": {"slot": "bicep"}, "get_workout_history": {"days": 7}, "get_todays_workout": {},
            "get_daily_health": {}, "move_workout": {"plan_id": pid, "from_day": "sunday", "to_day": "saturday"},
            "swap_exercise": {"plan_id": pid, "day_of_week": "monday", "slot": "calf", "template_id": "calf-2"},
        }
        assert tools == set(calls) | {"prepare_week", "choose_exercises"}
        for name, args in calls.items():
            await client.call_tool(name, args)
        return pid
    pid = with_client(run)
    assert hevy.calls == []
    assert planning.get_plan(db, pid).status == "draft"
