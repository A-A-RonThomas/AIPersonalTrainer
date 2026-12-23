"""
Deterministic double progression. All loads stored and processed in lbs.
Converted to/from kg only at the Hevy API boundary.

Three goal schemes, selected on ProgramState.goal:
  endurance    – load never climbs. Progress is made by climbing reps within a
                 band, then adding a set and resetting reps. Load only ever
                 moves down (deload on missed reps, or the one-time goal-switch
                 transition, which never adds weight under endurance).
  strength     – sets are fixed; load climbs instead. Progress is made by
                 climbing reps within a (low) band, then bumping load and
                 resetting reps. Load moves down only on deload.
  hypertrophy  – 6-12 rep progressive overload, 3 fixed sets. Mechanically
                 identical to strength (load climbs instead of sets), just a
                 higher rep band and a fixed 3-set cold-start default.

Decision per exercise per week:
  transition    – the latest reps fall outside the active scheme's band (a goal switch) → load repriced
                  from e1RM for the bottom of the new band
  progress_reps – all sets hit all reps, under rep cap → +1 rep
  add_set       – endurance, all sets hit all reps, at rep cap, under set cap → +1 set, reps reset
  progress_load – strength/hypertrophy, all sets hit all reps, at rep cap → load up, reps reset
  hold          – first session with missed reps (any number of sets) → repeat the same
                  prescription; or capped at max sets/reps
  deload        – missed reps again the next session at the same prescription, or had to drop
                  the weight mid-exercise on 2+ sets → load down ~10%, reps reset
"""

from dataclasses import dataclass

REP_BAND_MIN = 12
REP_BAND_MAX = 20
MAX_SETS = 5
DELOAD_FACTOR = 0.9
TRANSITION_RPE = 8  # effort a goal-switch transition prices the new rep target at


@dataclass(frozen=True)
class ProgressionScheme:
    rep_min: int
    rep_max: int
    max_sets: int
    deload_factor: float
    load_increment: int  # lbs added on hitting the rep cap; 0 = load never climbs (add a set instead)


SCHEMES: dict[str, ProgressionScheme] = {
    "endurance": ProgressionScheme(rep_min=REP_BAND_MIN, rep_max=REP_BAND_MAX, max_sets=MAX_SETS, deload_factor=DELOAD_FACTOR, load_increment=0),
    "strength": ProgressionScheme(rep_min=4, rep_max=6, max_sets=5, deload_factor=0.9, load_increment=5),
    "hypertrophy": ProgressionScheme(rep_min=6, rep_max=12, max_sets=3, deload_factor=0.9, load_increment=5),
}
DEFAULT_SCHEME = SCHEMES["endurance"]


def get_scheme(goal: str) -> ProgressionScheme:
    return SCHEMES.get(goal, DEFAULT_SCHEME)


def round5(lbs: float) -> int:
    """Round to nearest 5 lb increment."""
    return round(lbs / 5) * 5


def floor5(lbs: float) -> int:
    """Round down to a 5 lb increment — for loads derived from an estimate."""
    return int(lbs // 5) * 5


@dataclass
class SetResult:
    reps_prescribed: int
    reps_completed: int
    load_lbs: float
    completed: bool


@dataclass
class ProgressionDecision:
    action: str  # "transition" | "progress_reps" | "add_set" | "progress_load" | "hold" | "deload"
    new_load_lbs: int
    new_reps: int
    new_sets: int
    reason: str


def evaluate_sets(
    sets: list[SetResult],
    current_reps: int,
    current_sets: int,
    load_lbs: float,
    scheme: ProgressionScheme = DEFAULT_SCHEME,
    missed_previous_session: bool = False,
    dropped_sets: int = 0,
) -> ProgressionDecision:
    """missed_previous_session: the prior session at this same exercise/load/rep target also had
    missed reps. dropped_sets: sets logged below the session's top load (weight stripped mid-exercise)."""
    if not sets:
        return ProgressionDecision(
            "hold", round5(load_lbs), current_reps, current_sets, "no sets recorded"
        )

    total = len(sets)
    failed = sum(1 for s in sets if s.reps_completed < s.reps_prescribed)

    if failed == 0:
        if current_reps < scheme.rep_max:
            new_reps = min(current_reps + 1, scheme.rep_max)
            return ProgressionDecision(
                "progress_reps", round5(load_lbs), new_reps, current_sets,
                f"all reps hit → {new_reps} reps next week",
            )
        if scheme.load_increment > 0:
            new_load = round5(load_lbs + scheme.load_increment)
            return ProgressionDecision(
                "progress_load", new_load, scheme.rep_min, current_sets,
                f"hit {scheme.rep_max} reps for {current_sets} sets → {round5(load_lbs)}->{new_load} lbs, reset to {scheme.rep_min} reps",
            )
        if current_sets < scheme.max_sets:
            new_sets = current_sets + 1
            return ProgressionDecision(
                "add_set", round5(load_lbs), scheme.rep_min, new_sets,
                f"hit {scheme.rep_max} reps for {current_sets} sets → adding a set, reset to {scheme.rep_min} reps",
            )
        return ProgressionDecision(
            "hold", round5(load_lbs), current_reps, current_sets,
            f"capped at {scheme.max_sets} sets x {scheme.rep_max} reps — holding",
        )

    deload = round5(load_lbs * scheme.deload_factor)
    if dropped_sets >= 2:
        return ProgressionDecision(
            "deload", deload, scheme.rep_min, current_sets,
            f"had to drop the weight on {dropped_sets} sets → deload to {deload} lbs, reset to {scheme.rep_min} reps",
        )
    if missed_previous_session:
        return ProgressionDecision(
            "deload", deload, scheme.rep_min, current_sets,
            f"missed reps two sessions running at {round5(load_lbs)} lbs × {current_reps} → deload to {deload} lbs, reset to {scheme.rep_min} reps",
        )
    return ProgressionDecision(
        "hold", round5(load_lbs), current_reps, current_sets,
        f"{failed}/{total} sets short of {current_reps} reps → repeating {current_sets}×{current_reps} @ {round5(load_lbs)} "
        f"(deloads if missed again)",
    )


def hold_alternative(current_reps: int, current_sets: int, current_load: float) -> ProgressionDecision:
    """Pre-computed conservative alternative to a proposed progression — used only by the
    Claude bounded-review step, which may pick this instead of the engine's default but
    can never invent its own numbers."""
    return ProgressionDecision(
        "hold", round5(current_load), current_reps, current_sets,
        "coach review held back this week's progression",
    )


def deload_alternative(
    current_reps: int, current_sets: int, current_load: float, scheme: ProgressionScheme,
) -> ProgressionDecision:
    """Pre-computed conservative alternative to a proposed progression or a hold — see hold_alternative."""
    deload = round5(current_load * scheme.deload_factor)
    return ProgressionDecision(
        "deload", deload, scheme.rep_min, current_sets,
        f"coach review deloaded this week — {deload} lbs, reset to {scheme.rep_min} reps",
    )
