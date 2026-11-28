"""
Per-exercise weekly evaluation. All loads in lbs.

Goal fork: endurance vs strength vs hypertrophy (see app.engine.progression.SCHEMES).
The only special case is a one-time transition for any exercise whose most recent
history shows fewer reps than the *active* scheme's rep_min — e.g. switching from
strength (4-6 reps) into hypertrophy (6-12) or endurance (12-20): that gets a load
cut and a rep reset up to the new scheme's floor instead of normal double
progression (which would otherwise just +1 the old reps), after which it behaves
like any other exercise. In steady state (no goal switch) this never fires, since
every progression decision already keeps reps >= the active scheme's rep_min.

A set logged at a lighter load than the heaviest one in the same session counts
as failed regardless of reps hit at that lighter weight — see _sets_from_history.
This is what lets a mid-exercise weight drop trigger hold/deload instead of
reading as a clean pass.

build_eval_map also returns, alongside each default decision, a set of
pre-computed conservative alternatives (hold/deload) for exercises the engine
proposes to progress. Those exist only so the Claude bounded-review step in
the trainer layer can pick a more conservative option when history/notes
justify it — Claude selects from this fixed menu, it never computes its own
numbers, and decisions that are already hold/deload/transition get no
alternatives (nothing for Claude to soften further).
"""

from app.engine.progression import (
    ProgressionDecision,
    SetResult,
    TRANSITION_FACTOR,
    deload_alternative,
    evaluate_sets,
    get_scheme,
    hold_alternative,
    round5,
)
from app.models import ExerciseHistory

PROGRESSION_ACTIONS = {"progress_reps", "add_set", "progress_load"}


def _max_load(h: ExerciseHistory) -> float:
    if not h.sets_data:
        return 0.0
    return max((s.get("load_lbs") or 0) for s in h.sets_data)


def _sets_from_history(h: ExerciseHistory) -> list[SetResult]:
    """Build per-set results from a logged session, treating a load drop within the
    exercise as a failed set regardless of the rep count hit at the lighter weight.

    The plan always prescribes one uniform load across every set of an exercise
    (see _fill_sets), so the heaviest load actually logged that session IS the
    prescription — any set logged below it means the user couldn't hold the
    prescribed weight and had to back off mid-exercise. Hevy gives no separate
    "target reps" field (it only records what was actually done, and always marks
    sets completed), so without this, a dropped-weight set that still hit some rep
    count at the lighter load read as a clean success and progression kept
    climbing straight past a weight the user had already struggled to hold.
    """
    prescribed_load = _max_load(h)
    return [
        SetResult(
            reps_prescribed=s.get("reps") or 0,
            reps_completed=(
                0 if (s.get("load_lbs") or 0) < prescribed_load
                else (s.get("reps") or 0) if s.get("completed") else 0
            ),
            load_lbs=s.get("load_lbs") or 0,
            completed=s.get("completed", False),
        )
        for s in h.sets_data
    ]


def evaluate_exercise(
    exercise_template_id: str,
    slot: str,
    history: list[ExerciseHistory],
    goal: str = "endurance",
) -> ProgressionDecision:
    scheme = get_scheme(goal)

    if not history:
        return ProgressionDecision("hold", 0, scheme.rep_min, 0, "no history — cold start, hold load")

    sorted_h = sorted(history, key=lambda h: h.week_number, reverse=True)
    last_week = sorted_h[0]

    sets = _sets_from_history(last_week)

    current_load = _max_load(last_week)
    current_reps = max((s.reps_prescribed for s in sets), default=0)
    current_sets = len(sets)

    if current_reps and current_reps < scheme.rep_min:
        new_load = round5(current_load * TRANSITION_FACTOR)
        return ProgressionDecision(
            "transition", new_load, scheme.rep_min, current_sets,
            f"switching to {goal} scheme — {current_load}->{new_load} lbs, {scheme.rep_min} reps",
        )

    return evaluate_sets(sets, current_reps, current_sets, current_load, scheme)


def evaluate_exercise_with_alternatives(
    exercise_template_id: str,
    slot: str,
    history: list[ExerciseHistory],
    goal: str = "endurance",
) -> tuple[ProgressionDecision, dict[str, ProgressionDecision]]:
    """Like evaluate_exercise, but also returns the review menu (empty unless the
    default decision is a progression)."""
    decision = evaluate_exercise(exercise_template_id, slot, history, goal)
    if decision.action not in PROGRESSION_ACTIONS or not history:
        return decision, {}

    scheme = get_scheme(goal)
    last_week = sorted(history, key=lambda h: h.week_number, reverse=True)[0]
    current_load = _max_load(last_week)
    current_reps = max((s.get("reps") or 0 for s in last_week.sets_data), default=0)
    current_sets = len(last_week.sets_data)

    alternatives = {
        "hold": hold_alternative(current_reps, current_sets, current_load),
        "deload": deload_alternative(current_reps, current_sets, current_load, scheme),
    }
    return decision, alternatives


def build_eval_map(
    history_rows: list[ExerciseHistory],
    goal: str = "endurance",
) -> tuple[
    dict[str, ProgressionDecision],
    dict[str, ProgressionDecision],
    dict[str, dict[str, ProgressionDecision]],
    dict[str, dict[str, ProgressionDecision]],
]:
    from collections import defaultdict

    by_id: dict[str, list[ExerciseHistory]] = defaultdict(list)
    by_slot: dict[str, list[ExerciseHistory]] = defaultdict(list)
    id_to_slot: dict[str, str] = {}

    for row in history_rows:
        by_id[row.exercise_template_id].append(row)
        by_slot[row.slot].append(row)
        id_to_slot[row.exercise_template_id] = row.slot

    id_map: dict[str, ProgressionDecision] = {}
    id_alt_map: dict[str, dict[str, ProgressionDecision]] = {}
    for eid, rows in by_id.items():
        decision, alts = evaluate_exercise_with_alternatives(eid, id_to_slot[eid], rows, goal)
        id_map[eid] = decision
        if alts:
            id_alt_map[eid] = alts

    slot_map: dict[str, ProgressionDecision] = {}
    slot_alt_map: dict[str, dict[str, ProgressionDecision]] = {}
    for slot, rows in by_slot.items():
        decision, alts = evaluate_exercise_with_alternatives("", slot, rows, goal)
        slot_map[slot] = decision
        if alts:
            slot_alt_map[slot] = alts

    return id_map, slot_map, id_alt_map, slot_alt_map
