"""Building a week, matching workouts to it, and approving it."""

from datetime import date

import pytest

from app.engine.split import DAYS_OF_WEEK, date_of, week_split
from app.models import ExerciseHistory, ExerciseTemplate
from app.services import planning
from app.services.planning import PlanningError
from conftest import approved_plan, workout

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
    """A finished draft for the week of Dec 13, every load set to 100."""
    planning.set_picks(db, draft, first_options(db, draft))
    loads = {c["exercise_template_id"]: 100 for c in planning.coaching_menu(db, draft)["cold_start"]}
    return planning.set_coaching(db, draft, {}, loads, "Notes.")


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


def test_claude_cannot_set_numbers_the_engine_owns(db, draft):
    db.add(ExerciseHistory(exercise_template_id="chest_compound-1", exercise_name="bench", slot="chest_compound",
                           workout_date=date(2026, 12, 7), week_number=4,
                           sets_data=[{"reps": 8, "load_lbs": 150, "completed": True}] * 3))
    db.commit()
    planning.set_picks(db, draft, first_options(db, draft))
    with pytest.raises(PlanningError, match="already priced"):
        planning.set_coaching(db, draft, {}, {"chest_compound-1": 300}, None)
    with pytest.raises(PlanningError, match="must be 'accept' or one of"):
        planning.set_coaching(db, draft, {"chest_compound-1": "progress_load"}, {}, None)

    def bench():
        sets = next(e for e in draft.plan_json["days"][0]["exercises"] if e["slot"] == "chest_compound")["sets"]
        return len(sets), sets[0]["reps"], sets[0]["load_lbs"]
    assert bench() == (3, 9, 150)
    planning.set_coaching(db, draft, {"chest_compound-1": "hold"}, {}, None)
    assert bench() == (3, 8, 150)


@pytest.mark.parametrize("equipment, borrowed", [("machine", True), ("dumbbell", False), ("none", False)])
def test_a_new_exercise_only_borrows_weight_from_the_same_equipment(db, draft, equipment, borrowed):
    db.query(ExerciseTemplate).update({"equipment": "machine"})
    db.query(ExerciseTemplate).filter_by(template_id="core-2").update({"equipment": equipment})
    db.add(ExerciseHistory(exercise_template_id="core-1", exercise_name="cable crunch", slot="core",
                           workout_date=date(2026, 12, 7), week_number=4,
                           sets_data=[{"reps": 9, "load_lbs": 170, "completed": True}] * 3))
    db.commit()
    picks = first_options(db, draft)
    picks["monday"]["core"] = "core-2"
    planning.set_picks(db, draft, picks)
    ex = next(e for e in draft.plan_json["days"][1]["exercises"] if e["slot"] == "core")
    cold = {c["exercise_template_id"] for c in planning.coaching_menu(db, draft)["cold_start"]}
    assert (ex["sets"][0]["load_lbs"] == 170) == borrowed
    assert ("core-2" in cold) != borrowed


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


def test_editing_an_approved_week_waits_for_another_approval(db, hevy, ready):
    approve(db, hevy, ready)
    hevy.calls.clear()
    planning.move_workout(db, ready, "thursday", "friday")
    assert hevy.calls == []
    hevy.deleted.add(ready.plan_json["hevy_routine_ids"]["sunday"])  # removed by hand in Hevy
    approve(db, hevy, ready)
    assert [m for m, _ in hevy.titles] == ["POST", "PUT", "PUT", "PUT"]
    assert hevy.titles[-1] == ("PUT", "W5 Lower — Dec 18")  # Thursday's routine, reused for Friday
