"""Building a week, matching workouts to it, and approving it."""

from datetime import date

import pytest

from app.engine.split import DAYS_OF_WEEK, date_of, week_split
from app.models import ExerciseHistory, ExerciseTemplate
from app.services import planning
from app.services.planning import PlanningError, PrescriptionError
from conftest import approved_plan, full_week, workout

SUNDAY = date(2026, 12, 13)


def first_options(db, plan):
    menu = planning.selection_menu(db, plan)
    return {d["day_of_week"]: {s["slot"]: s["options"][0]["template_id"] for s in d["slots"]} for d in menu["days"]}


@pytest.fixture
def draft(db, hevy, set_today):
    set_today(2026, 12, 12)
    return planning.prepare_week(db, hevy, "", "")


@pytest.fixture
def ready(db, draft):
    """A finished draft for the week of Dec 13, every exercise 3 x 8 @ 100 at RPE 8."""
    planning.set_picks(db, draft, first_options(db, draft))
    return planning.set_prescriptions(db, draft, full_week(db, draft), "Notes.")


def approve(db, hevy, plan):
    return planning.approve_and_push(db, hevy, plan, planning.plan_revision(plan))


# Which week

@pytest.mark.parametrize("schedule", ["upper_lower", "ppl"])
@pytest.mark.parametrize("days", [3, 4, 6])
def test_every_layout_fills_a_week(schedule, days):
    split = week_split(schedule, days)
    assert len(split) == 7 and sum(t != "rest" for t in split) == days


def test_dates_within_a_week():
    assert [date_of(SUNDAY, dow).day for dow in DAYS_OF_WEEK] == list(range(13, 20))
    assert date_of(date(2026, 12, 7), "sunday") == SUNDAY  # plans from before weeks started on Sunday


@pytest.mark.parametrize("today, start", [
    ((2026, 12, 12), SUNDAY), ((2026, 12, 13), SUNDAY), ((2026, 12, 14), date(2026, 12, 20)),
])
def test_a_new_week_starts_on_the_next_sunday(db, hevy, set_today, today, start):
    set_today(*today)
    assert planning.prepare_week(db, hevy, "", "").start_date == start


def test_planning_again_moves_past_an_approved_week(db, hevy, ready):
    approve(db, hevy, ready)
    assert planning.resolve_start(db) == date(2026, 12, 20)
    assert planning.resolve_start(db, SUNDAY) == SUNDAY  # re-planning has to be asked for
    with pytest.raises(PlanningError, match="start on Sunday"):
        planning.resolve_start(db, date(2026, 12, 14))


# Matching workouts to plans

@pytest.mark.parametrize("title, start, week", [
    ("W4 Upper — Dec 13", "2026-12-12T17:00:00+00:00", 4),   # done the day before its week starts
    ("W3 Lower — Dec 8", "2026-12-13T17:00:00+00:00", 3),    # done after its week ended
    ("Evening lift", "2026-12-09T17:00:00+00:00", 3),        # no week in the title: go by date
    ("W3 Upper — Dec 6", "2027-01-20T17:00:00+00:00", 0),    # an old routine reused much later
])
def test_a_workout_belongs_to_the_plan_it_was_done_from(db, hevy, set_today, title, start, week):
    set_today(2026, 12, 19)
    for number, sunday in ((3, date(2026, 12, 6)), (4, SUNDAY)):
        approved_plan(db, number, sunday, {"sunday": ("upper", {"bicep-1": (3, 8, 50)})})
    hevy.workouts = [workout(title, start, {"bicep-1": [(8, 50)] * 3})]
    for _ in range(2):  # syncing again must not duplicate
        planning.sync_recent_workouts(db, hevy)
    assert db.query(ExerciseHistory).one().week_number == week


def test_a_replanned_week_wins_over_the_one_it_replaced(db, hevy, set_today):
    set_today(2026, 12, 19)
    for number in (3, 4):
        approved_plan(db, number, SUNDAY, {"sunday": ("upper", {"bicep-1": (3, 8, 50)})})
    hevy.workouts = [workout("Evening lift", "2026-12-14T17:00:00+00:00", {"bicep-1": [(8, 50)] * 3})]
    planning.sync_recent_workouts(db, hevy)
    assert db.query(ExerciseHistory).one().week_number == 4


# Claude's input is checked against the menu

@pytest.mark.parametrize("day, slot, pick", [
    ("sunday", "bicep", "made-up"), ("sunday", "bicep", "calf-1"), ("sunday", "calf", "calf-1"), ("tuesday", "bicep", "bicep-1"),
])
def test_picks_outside_the_menu_are_rejected(db, draft, day, slot, pick):
    picks = first_options(db, draft)
    picks.setdefault(day, {})[slot] = pick
    with pytest.raises(PlanningError):
        planning.set_picks(db, draft, picks)
    assert not any(d["exercises"] for d in draft.plan_json["days"])


def exercise(plan, day, slot):
    return next(e for d in plan.plan_json["days"] if d["day_of_week"] == day for e in d["exercises"] if e["slot"] == slot)


def test_claudes_prescription_becomes_the_sets_and_the_engine_stays_a_reference(db, draft):
    db.add(ExerciseHistory(exercise_template_id="chest_compound-1", exercise_name="bench", slot="chest_compound",
                           workout_date=date(2026, 12, 7), week_number=4,
                           sets_data=[{"reps": 8, "load_lbs": 150, "completed": True}] * 3))
    db.commit()
    planning.set_picks(db, draft, first_options(db, draft))
    week = full_week(db, draft, reason="compared to chest_compound 1",
                     sunday={"chest_compound": dict(sets=4, reps=6, load_lbs=155, target_rpe=8.5, reason="150 x 8 clean")})
    planning.set_prescriptions(db, draft, week, None)

    bench = exercise(draft, "sunday", "chest_compound")
    assert [(st["reps"], st["load_lbs"], st["rpe_target"]) for st in bench["sets"]] == [(6, 155, 8.5)] * 4
    # +1 rep at 150 would imply an e1RM over the cap (150 x 8 with no RPE logged reads as RIR 0), so the
    # engine's reference is fitted down to the heaviest load that passes at 9 reps and RPE 8.
    engine = bench["_engine"]
    assert (engine["sets"], engine["reps"], engine["load_lbs"], engine["target_rpe"]) == (3, 9, 145, 8)
    assert "implied e1RM cap" in engine["reason"]
    row = next(e for d in planning.plan_view(db, draft)["days"] for e in d["exercises"] if e["slot"] == "chest_compound")
    assert row["reason"] == "150 x 8 clean" and row["engine"] == {"sets": 3, "reps": 9, "load_lbs": 145}
    assert row["no_history"] is False
    assert draft.plan_json["_generation"]["stage"] == "ready"


def test_an_invalid_week_returns_every_error_and_saves_nothing(db, draft):
    planning.set_picks(db, draft, first_options(db, draft))
    week = full_week(db, draft, sunday={"chest_compound": dict(reps=0, target_rpe=8.3, reason=" "),
                                        "bicep": dict(template_id="bicep-2")})
    week = [e for e in week if not (e["day"] == "monday" and e["slot"] == "calf")]
    week.append(dict(week[0]))
    week.append({**week[1], "day": "tuesday"})
    before = planning.plan_revision(draft)
    with pytest.raises(PrescriptionError) as rejected:
        planning.set_prescriptions(db, draft, week, "Notes.")
    found = {(e["day"], e["slot"], e["rule"]) for e in rejected.value.errors}
    assert found == {
        ("sunday", "chest_compound", "out_of_bounds"), ("sunday", "chest_compound", "invalid_value"),
        ("sunday", "chest_compound", "missing_reason"), ("sunday", "bicep", "exercise_mismatch"),
        ("monday", "calf", "missing"), (week[0]["day"], week[0]["slot"], "duplicate"),
        ("tuesday", week[1]["slot"], "unknown_slot"),
    }
    assert all(set(e) == {"day", "slot", "rule", "submitted", "allowed", "message"} for e in rejected.value.errors)
    db.refresh(draft)
    assert planning.plan_revision(draft) == before and draft.trainer_notes is None
    assert not any(e.get("_prescription") for d in draft.plan_json["days"] for e in d["exercises"])


def test_a_swapped_in_exercise_needs_a_new_prescription(db, hevy, ready):
    planning.swap_exercise(db, ready, "sunday", "bicep", "bicep-2")
    assert exercise(ready, "sunday", "bicep")["sets"] == []
    with pytest.raises(PlanningError, match="Needs a prescription first: sunday bicep"):
        approve(db, hevy, ready)
    entry = dict(day="sunday", slot="bicep", template_id="bicep-2", sets=2, reps=10, load_lbs=30, target_rpe=9, reason="like bicep 1")
    planning.set_prescriptions(db, ready, [entry], None)  # just the swapped exercise; the rest are kept
    assert len(exercise(ready, "sunday", "bicep")["sets"]) == 2
    approve(db, hevy, ready)
    assert ready.status == "approved" and len(hevy.calls) == 4


def test_moving_a_day_keeps_its_prescriptions(db, ready):
    planning.set_prescriptions(db, ready, [dict(day="monday", slot="calf", template_id="calf-1", sets=4, reps=12,
                                                load_lbs=200, target_rpe=8, reason="calf")], None)
    planning.move_workout(db, ready, "monday", "tuesday")
    assert [(len(e["sets"]), e["sets"][0]["load_lbs"]) for e in [exercise(ready, "tuesday", "calf")]] == [(4, 200)]


def test_a_week_from_before_claude_prescribed_keeps_its_sets_when_edited(db, hevy, set_today):
    set_today(2026, 12, 14)
    old = approved_plan(db, 4, SUNDAY, {"sunday": ("upper", {"chest_compound-1": (3, 7, 185), "bicep-1": (2, 10, 50)})})
    planning.move_workout(db, old, "sunday", "tuesday")
    assert [(len(e["sets"]), e["sets"][0]["reps"], e["sets"][0]["load_lbs"]) for e in
            next(d for d in old.plan_json["days"] if d["day_of_week"] == "tuesday")["exercises"]] == [(3, 7, 185), (2, 10, 50)]


@pytest.mark.parametrize("equipment, suggested", [("machine", True), ("dumbbell", False), ("none", False)])
def test_a_new_exercise_only_borrows_weight_from_the_same_equipment(db, draft, equipment, suggested):
    """Cable crunch weight once landed on a hanging knee raise. A new exercise gets an engine
    suggestion from its slot's last exercise only on the same equipment."""
    db.query(ExerciseTemplate).update({"equipment": "machine"})
    db.query(ExerciseTemplate).filter_by(template_id="core-2").update({"equipment": equipment})
    db.add(ExerciseHistory(exercise_template_id="core-1", exercise_name="cable crunch", slot="core",
                           workout_date=date(2026, 12, 7), week_number=4,
                           sets_data=[{"reps": 9, "load_lbs": 170, "completed": True}] * 3))
    db.commit()
    picks = first_options(db, draft)
    picks["monday"]["core"] = "core-2"
    planning.set_picks(db, draft, picks)
    item = next(i for i in planning.prescription_menu(db, draft)["exercises"] if i["day"] == "monday" and i["slot"] == "core")
    assert ("engine_suggestion" in item) == suggested and item["no_history"] is True
    if suggested:
        assert item["engine_suggestion"]["load_lbs"] == 170


# Nothing reaches Hevy without an approval of exactly what was shown

def test_approving_pushes_each_lifting_day_and_advances_the_week(db, hevy, ready):
    assert hevy.calls == []
    approve(db, hevy, ready)
    assert hevy.titles == [("POST", "W5 Upper — Dec 13"), ("POST", "W5 Lower — Dec 14"),
                           ("POST", "W5 Upper — Dec 16"), ("POST", "W5 Lower — Dec 17")]
    assert ready.status == "approved" and planning.get_state(db).current_week == 6


def test_an_outdated_card_cannot_push(db, hevy, ready):
    stale = planning.plan_revision(ready)
    planning.move_workout(db, ready, "sunday", "saturday")
    with pytest.raises(PlanningError, match="out of date"):
        planning.approve_and_push(db, hevy, ready, stale)
    assert hevy.calls == [] and ready.status == "draft"


def test_an_unfinished_plan_cannot_be_approved(db, hevy, draft):
    with pytest.raises(PlanningError):
        approve(db, hevy, draft)
    assert hevy.calls == []


def test_approving_a_second_plan_for_a_week_supersedes_the_first(db, hevy, ready, set_today):
    approve(db, hevy, ready)
    first = ready
    replan = planning.prepare_week(db, hevy, "", "", SUNDAY)
    planning.set_picks(db, replan, first_options(db, replan))
    planning.set_prescriptions(db, replan, full_week(db, replan), None)
    approve(db, hevy, replan)
    db.refresh(first)
    assert (first.status, replan.status) == ("superseded", "approved")
    assert replan.plan_json["_replaced_plans"] == [first.id]
    assert planning.current_plan(db, SUNDAY).id == replan.id
    with pytest.raises(PlanningError, match="replaced"):
        planning.move_workout(db, first, "sunday", "saturday")

    # A session done from the first plan's routine is still scored against it.
    set_today(2026, 12, 19)
    hevy.workouts = [workout(f"W{first.week_number} Upper — Dec 13", "2026-12-13T17:00:00+00:00", {"bicep-1": [(8, 100)] * 3})]
    planning.sync_recent_workouts(db, hevy)
    assert db.query(ExerciseHistory).one().week_number == first.week_number


def test_the_target_rpe_reaches_hevy_in_the_exercise_notes(db, hevy, ready):
    approve(db, hevy, ready)
    assert {ex["notes"] for _, routine in hevy.calls for ex in routine["exercises"]} == {"Target RPE 8"}


def test_editing_an_approved_week_waits_for_another_approval(db, hevy, ready):
    approve(db, hevy, ready)
    hevy.calls.clear()
    planning.move_workout(db, ready, "thursday", "friday")
    assert hevy.calls == []
    hevy.deleted.add(ready.plan_json["hevy_routine_ids"]["sunday"])  # removed by hand in Hevy
    approve(db, hevy, ready)
    assert [m for m, _ in hevy.titles] == ["POST", "PUT", "PUT", "PUT"]
    assert hevy.titles[-1] == ("PUT", "W5 Lower — Dec 18")  # Thursday's routine, reused for Friday
