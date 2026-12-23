"""What the engine prescribes next, given what was planned and what was done."""

from datetime import date

import pytest

from app.engine.evaluation import evaluate_exercise, evaluate_exercise_with_alternatives
from app.models import ExerciseHistory


def session(sets, week=1):
    return ExerciseHistory(
        exercise_template_id="x", exercise_name="x", slot="s", week_number=week, workout_date=date(2026, 11, week * 7),
        sets_data=[{"reps": r, "load_lbs": lbs, "completed": True} for r, lbs in sets],
    )


def decide(*sessions, goal="hypertrophy", planned=None, planned_goal=None):
    """planned: (reps, lbs) the approved plans prescribed, every week, under planned_goal (default: goal)."""
    rx = {(s.week_number, "x"): (*planned, planned_goal or goal) for s in sessions} if planned else {}
    d = evaluate_exercise("x", "s", list(sessions), goal, rx)
    return d.action, d.new_sets, d.new_reps, d.new_load_lbs


@pytest.mark.parametrize("goal, sets, expected", [
    ("hypertrophy", [(8, 100)] * 3, ("progress_reps", 3, 9, 100)),
    ("hypertrophy", [(12, 100)] * 3, ("progress_load", 3, 6, 105)),
    ("strength", [(6, 200)] * 5, ("progress_load", 5, 4, 205)),
    ("endurance", [(20, 50)] * 3, ("add_set", 4, 12, 50)),  # load never climbs under endurance
    ("endurance", [(20, 50)] * 5, ("hold", 5, 20, 50)),
])
def test_clean_session_progresses_by_the_goals_scheme(goal, sets, expected):
    assert decide(session(sets), goal=goal) == expected


def test_first_miss_holds():
    assert decide(session([(8, 205), (7, 205), (6, 205)]), planned=(8, 205)) == ("hold", 3, 8, 205)


def test_second_miss_in_a_row_deloads():
    misses = session([(8, 205), (7, 205), (6, 205)], week=1), session([(8, 205), (7, 205), (7, 205)], week=2)
    assert decide(*misses, planned=(8, 205)) == ("deload", 3, 6, 185)


def test_a_clean_session_between_misses_resets_the_count():
    missed, clean = [(8, 205), (8, 205), (7, 205)], [(8, 205)] * 3
    assert decide(session(missed, 1), session(clean, 2), session(missed, 3), planned=(8, 205))[0] == "hold"


def test_dropping_the_weight_on_two_sets_deloads_immediately():
    assert decide(session([(8, 200), (8, 180), (8, 160)]), planned=(8, 200)) == ("deload", 3, 6, 180)


def test_extra_reps_on_one_set_do_not_inflate_the_target():
    """Hevy doesn't record targets. Without the plan's, 6/6/10 read as a clean 10-rep week."""
    assert decide(session([(6, 205), (6, 205), (10, 205)]), planned=(6, 205)) == ("progress_reps", 3, 7, 205)


@pytest.mark.parametrize("done, planned, expected", [
    ([(6, 225)] * 3, (8, 205), ("progress_reps", 3, 7, 225)),
    ([(12, 50)] * 3, (6, 55), ("progress_load", 3, 6, 55)),
    ([(8, 225), (7, 225), (6, 225)], (8, 205), ("hold", 3, 7, 225)),
])
def test_a_different_weight_than_planned_builds_from_the_weight_lifted(done, planned, expected):
    assert decide(session(done), planned=planned) == expected


@pytest.mark.parametrize("done", [[(7, 185), (7, 185), (5, 185)], [(5, 185), (5, 185), (7, 185)]])
def test_going_heavier_never_reads_as_a_goal_switch(done):
    """7/7/5 at 185 against a 7 x 165 plan once read as a 5-rep target and cut bench to 130."""
    action, sets, reps, load = decide(session(done), planned=(7, 165))
    assert action == "hold" and load == 185 and reps >= 6


@pytest.mark.parametrize("planned", [None, (5, 200)])
def test_switching_to_a_higher_rep_goal_reprices_from_e1rm(planned):
    """5 x 200 (no RPE, so read as to failure) is an e1RM of 233; 6 reps at RPE 8 is 184 → 180.
    The old fixed 30% cut made it 140. Sets come into hypertrophy's range."""
    assert decide(session([(5, 200)] * 5), planned=planned, planned_goal="strength") == ("transition", 3, 6, 180)


@pytest.mark.parametrize("done, expected", [
    ([(7, 185), (7, 185), (6, 185)], ("transition", 3, 4, 190)),     # plan 47's bench, a held lift
    ([(11, 135), (11, 135), (10, 135)], ("transition", 3, 4, 150)),  # plan 47's row, a held lift
    ([(11, 150)] * 3, ("transition", 3, 4, 170)),                    # clean 3x11 is not "hit the 6-rep cap"
])
def test_switching_to_a_lower_rep_goal_reprices_held_and_clean_lifts_alike(done, expected):
    planned = (done[0][0], done[0][1])
    assert decide(session(done), goal="strength", planned=planned, planned_goal="hypertrophy") == expected


@pytest.mark.parametrize("old, new", [(a, b) for a in ("endurance", "strength", "hypertrophy")
                                      for b in ("endurance", "strength", "hypertrophy") if a != b])
@pytest.mark.parametrize("missed", [False, True])
def test_changing_the_goal_never_leaves_reps_outside_the_new_range(old, new, missed):
    from app.engine.progression import get_scheme
    for reps in range(get_scheme(old).rep_min, get_scheme(old).rep_max + 1):
        done = [(reps, 100)] * 2 + [(reps - 1 if missed else reps, 100)]
        _, sets, new_reps, load = decide(session(done), goal=new, planned=(reps, 100), planned_goal=old)
        scheme = get_scheme(new)
        assert scheme.rep_min <= new_reps <= scheme.rep_max and 1 <= sets <= scheme.max_sets
        if new == "endurance":
            assert load <= 100


def test_endurance_transition_never_adds_weight():
    """10 x 100 is an e1RM of 133; 12 reps at RPE 8 would be 95, so it drops — but never rises."""
    assert decide(session([(8, 100)] * 3), goal="endurance", planned=(8, 100), planned_goal="hypertrophy")[3] <= 100


def test_warm_up_sets_are_ignored():
    warm = [{"reps": 10, "load_lbs": 95, "completed": True, "set_type": "warmup", "rpe": None}]
    work = [{"reps": 8, "load_lbs": 205, "completed": True, "set_type": "normal", "rpe": 8}] * 3
    s = session([])
    s.sets_data = warm + work
    assert decide(s, planned=(8, 205)) == ("progress_reps", 3, 9, 205)


@pytest.mark.parametrize("sets, action, choices", [
    ([(8, 100)] * 3, "progress_reps", {"hold", "deload"}),
    ([(8, 100), (7, 100), (8, 100)], "hold", {"deload"}),
    ([(8, 100), (8, 90), (8, 80)], "deload", set()),
])
def test_claude_is_only_offered_more_conservative_options(sets, action, choices):
    rx = {(1, "x"): (8, 100, "hypertrophy")}
    decision, alternatives = evaluate_exercise_with_alternatives("x", "s", [session(sets)], "hypertrophy", rx)
    assert decision.action == action and set(alternatives) == choices
