"""
Per-exercise weekly evaluation: the engine's suggestion, shown to Claude and on the card as a
reference beside Claude's own prescription. All loads in lbs.

Rep range and set cap come from the same limits the validator enforces (app.engine.limits), by goal
and by the slot's kind (compound / isolation); the deload factor and load step from
app.engine.progression.SCHEMES. planning then clamps each suggestion to the rest of the per-exercise
limits (implied e1RM cap, load step, pain, endurance), so the reference never breaks a rule.
The only special case is a one-time transition for any exercise whose most recent
rep target falls outside the *active* scheme's band — a goal switch in either direction,
e.g. hypertrophy (6-12) into strength (4-6) or strength into endurance (12-20). Its load is
repriced from the exercise's current e1RM for the bottom of the new band at RPE 8 (never
above the last load under endurance), whatever the last session's outcome. Without it, a
hold repeated 3x7 under strength, and a clean 3x11 read as "hit the 6-rep cap" and became
+5 lbs x 4. In steady state it never fires: every decision keeps reps inside the band.

Only working sets count (normal and failure); warm-ups and drop sets are ignored.

Each logged set is scored against the rep target the approved plan prescribed
for that week (prescriptions: {(week_number, template_id): (reps, load_lbs, goal)}),
as long as it was done at the prescribed load. Hevy records
only what was done — no target — so without the plan every set "hit" its own rep
count and a 6/6/10 session against a 3x6 target read as a clean 10-rep week.
History with no matching plan (pre-app, or outside any approved week), or done at
a different load than planned (6 reps at 225 says nothing about a 205x8 target), falls back
to the middle rep count among the top-load sets, so one short set reads as a miss rather
than as the target — see _target_reps. A session done against a plan for the active goal
never reads below that goal's rep floor, so going heavier can't trigger the goal-switch cut.

A set logged at a lighter load than the heaviest one in the same session counts
as failed regardless of reps hit at that lighter weight — see _sets_from_history.
This is what lets a mid-exercise weight drop trigger hold/deload instead of
reading as a clean pass.

"""

from app.engine.e1rm import current_e1rm, load_for, session_e1rm, working_sets
from dataclasses import replace

from app.engine.limits import Limits
from app.engine.progression import (
    ProgressionDecision,
    ProgressionScheme,
    SetResult,
    TRANSITION_RPE,
    evaluate_sets,
    floor5,
    get_scheme,
    round5,
)
from app.models import ExerciseHistory

DEFAULT_LIMITS = Limits()


def scheme_for(goal: str, slot: str, limits: Limits | None = None) -> ProgressionScheme:
    """The goal's scheme with the rep range and set cap the validator enforces for this slot's kind."""
    limits = limits or DEFAULT_LIMITS
    lo, hi = limits.reps(goal, slot)
    return replace(get_scheme(goal), rep_min=lo, rep_max=hi, max_sets=limits.sets(goal)[1])


def _max_load(h: ExerciseHistory) -> float:
    return max(((s.get("load_lbs") or 0) for s in working_sets(h.sets_data)), default=0.0)


Prescriptions = dict[tuple[int, str], tuple[int, float, str]]


def _by_recency(history: list[ExerciseHistory]) -> list[ExerciseHistory]:
    """Newest first — an exercise can be trained twice in one week, so date breaks ties."""
    return sorted(history, key=lambda h: (h.week_number, h.workout_date), reverse=True)


def _latest(history: list[ExerciseHistory]) -> ExerciseHistory:
    return _by_recency(history)[0]


def _missed(h: ExerciseHistory, target_reps: int) -> bool:
    return any(s.reps_completed < s.reps_prescribed for s in _sets_from_history(h, target_reps))


def _missed_previous_session(history: list[ExerciseHistory], prescriptions: Prescriptions, goal: str | None = None,
                             rep_floor: int = 0) -> bool:
    """Did the session before the latest one — same exercise, same load, same rep target —
    also miss reps? Two misses in a row at one prescription is what earns a deload; a
    single off day only earns a hold."""
    ordered = _by_recency(history)
    last = ordered[0]
    target, load = _target_reps(last, prescriptions, goal, rep_floor), _max_load(last)
    for prev in ordered[1:]:
        if prev.exercise_template_id != last.exercise_template_id:
            continue
        same_rx = _max_load(prev) == load and _target_reps(prev, prescriptions, goal, rep_floor) == target
        return same_rx and _missed(prev, target)
    return False


def planned_reps(h: ExerciseHistory, prescriptions: Prescriptions) -> int | None:
    """The approved plan's rep target for this session, or None if it was done off-plan
    (no matching plan, or a different load than prescribed)."""
    reps, load, _goal = prescriptions.get((h.week_number, h.exercise_template_id), (None, 0, None))
    return reps if reps and round5(load) == round5(_max_load(h)) else None


def _target_reps(h: ExerciseHistory, prescriptions: Prescriptions, goal: str | None = None, rep_floor: int = 0) -> int:
    """The rep target this session was performed against.

    Off plan (no plan, or a different load), the middle rep count of the top-load sets: 7/7/5
    reads as a 7-rep target with one miss. If a plan for the active goal covered the session,
    the target is kept inside that goal's rep band. Only sessions done under another goal (or
    none) can read below it, and those get the one-time goal-switch transition."""
    planned = planned_reps(h, prescriptions)
    if planned:
        return planned
    top = _max_load(h)
    reps = sorted((s.get("reps") or 0) for s in working_sets(h.sets_data) if (s.get("load_lbs") or 0) >= top)
    target = reps[(len(reps) - 1) // 2] if reps else 0
    plan = prescriptions.get((h.week_number, h.exercise_template_id))
    if goal and plan and plan[2] == goal:
        target = max(target, rep_floor)
    return target


def _sets_from_history(h: ExerciseHistory, target_reps: int) -> list[SetResult]:
    """Score each logged set against the session's rep target, treating a load drop within the
    exercise as a failed set regardless of the rep count hit at the lighter weight.

    The plan always prescribes one uniform load across every set of an exercise
    (see planning.rebuild), so the heaviest load actually logged that session IS the
    prescription — any set logged below it means the user couldn't hold the
    prescribed weight and had to back off mid-exercise. Hevy always marks sets
    completed, so without this a dropped-weight set read as a clean success and
    progression kept climbing past a weight the user had already struggled to hold.
    """
    prescribed_load = _max_load(h)
    return [
        SetResult(
            reps_prescribed=target_reps,
            reps_completed=(
                0 if (s.get("load_lbs") or 0) < prescribed_load
                else (s.get("reps") or 0) if s.get("completed") else 0
            ),
            load_lbs=s.get("load_lbs") or 0,
            completed=s.get("completed", False),
        )
        for s in working_sets(h.sets_data)
    ]


def _transition(history: list[ExerciseHistory], last: ExerciseHistory, current_reps: int, current_sets: int,
                current_load: float, goal: str, scheme: ProgressionScheme) -> ProgressionDecision:
    """Reprice a lift whose reps fall outside the active band: bottom of the band at RPE 8, from
    the exercise's current e1RM. Endurance never adds weight, even when the estimate allows it."""
    same = [h for h in _by_recency(history) if h.exercise_template_id == last.exercise_template_id]
    est = current_e1rm([session_e1rm(h.sets_data) for h in same])
    new_load = floor5(load_for(est.value, scheme.rep_min, TRANSITION_RPE)) if est else 0
    if scheme.load_increment == 0:
        new_load = min(new_load, round5(current_load))
    new_sets = max(1, min(current_sets, scheme.max_sets))
    basis = f"e1RM {est.value:g}" if est else "no load logged"
    return ProgressionDecision(
        "transition", new_load, scheme.rep_min, new_sets,
        f"{current_reps} reps is outside the {goal} range ({scheme.rep_min}-{scheme.rep_max}) → repriced from "
        f"{basis}: {new_sets}×{scheme.rep_min} @ {new_load} lbs",
    )


def evaluate_exercise(
    exercise_template_id: str,
    slot: str,
    history: list[ExerciseHistory],
    goal: str = "endurance",
    prescriptions: Prescriptions | None = None,
    limits: Limits | None = None,
) -> ProgressionDecision:
    scheme = scheme_for(goal, slot, limits)

    if not history:
        return ProgressionDecision("hold", 0, scheme.rep_min, 0, "no history — cold start, hold load")

    prescriptions = prescriptions or {}
    last = _latest(history)
    current_reps = _target_reps(last, prescriptions, goal, scheme.rep_min)
    sets = _sets_from_history(last, current_reps)
    current_load = _max_load(last)
    current_sets = len(sets)
    dropped = sum(1 for s in sets if s.load_lbs < current_load)

    if current_reps and not scheme.rep_min <= current_reps <= scheme.rep_max:
        return _transition(history, last, current_reps, current_sets, current_load, goal, scheme)

    return evaluate_sets(
        sets, current_reps, current_sets, current_load, scheme,
        missed_previous_session=_missed_previous_session(history, prescriptions, goal, scheme.rep_min),
        dropped_sets=dropped,
    )


def build_eval_map(
    history_rows: list[ExerciseHistory],
    goal: str = "endurance",
    prescriptions: Prescriptions | None = None,
    limits: Limits | None = None,
    slots: dict[str, str] | None = None,
) -> tuple[dict[str, ProgressionDecision], dict[str, ProgressionDecision]]:
    """The engine's decision per exercise (by template_id) and per slot (from the slot's latest session).
    slots: each exercise's current slot, which decides its limits; a history row keeps the slot it was
    logged under, which may be older."""
    from collections import defaultdict

    by_id: dict[str, list[ExerciseHistory]] = defaultdict(list)
    by_slot: dict[str, list[ExerciseHistory]] = defaultdict(list)
    for row in history_rows:
        by_id[row.exercise_template_id].append(row)
        by_slot[row.slot].append(row)
    slots = slots or {}
    id_map = {eid: evaluate_exercise(eid, slots.get(eid, rows[0].slot), rows, goal, prescriptions, limits)
              for eid, rows in by_id.items()}
    slot_map = {slot: evaluate_exercise("", slot, rows, goal, prescriptions, limits) for slot, rows in by_slot.items()}
    return id_map, slot_map
