"""
Estimated one-rep max (e1RM), deterministic. All loads in lbs.

  e1RM = load * (1 + (reps + RIR) / 30), where RIR = 10 - RPE

A set with no logged RPE is treated as taken to failure (RIR 0), which can only
under-estimate, and the estimate is marked low confidence. So is any set over 10 reps,
where rep-based formulas lose accuracy. Bodyweight and zero-load sets have no estimate.

Session e1RM = the best working set. Current e1RM = median of the newest 3 sessions.
Warm-ups and drop sets never count (see working_sets).
"""

from dataclasses import dataclass
from statistics import median

WORKING_SET_TYPES = {"normal", "failure"}  # Hevy set types; "warmup" and "dropset" are left out
LOW_CONFIDENCE_REPS = 10
CURRENT_SESSIONS = 3
TREND_THRESHOLD = 0.02  # current vs the 3 sessions before it, as a fraction
BODYWEIGHT_EQUIPMENT = {"none"}


def working_sets(sets_data: list[dict]) -> list[dict]:
    """Rows synced before set types were stored hold only normal sets."""
    return [s for s in sets_data or [] if s.get("set_type", "normal") in WORKING_SET_TYPES]


def set_e1rm(load_lbs: float, reps: int, rpe: float | None) -> float:
    rir = max(0.0, 10 - rpe) if rpe is not None else 0.0
    return load_lbs * (1 + (reps + rir) / 30)


def load_for(e1rm: float, reps: int, rpe: float) -> float:
    """The load that, done for `reps` at `rpe`, matches an e1RM. Inverse of set_e1rm."""
    return e1rm / (1 + (reps + max(0.0, 10 - rpe)) / 30)


@dataclass(frozen=True)
class Estimate:
    value: float
    low_confidence: bool


def session_e1rm(sets_data: list[dict], equipment: str | None = None) -> Estimate | None:
    """Best working set of one session, or None (bodyweight, zero load, nothing logged)."""
    if equipment in BODYWEIGHT_EQUIPMENT:
        return None
    best: Estimate | None = None
    for s in working_sets(sets_data):
        load, reps, rpe = s.get("load_lbs") or 0, s.get("reps") or 0, s.get("rpe")
        if load <= 0 or reps <= 0:
            continue
        est = Estimate(round(set_e1rm(load, reps, rpe), 1), rpe is None or reps > LOW_CONFIDENCE_REPS)
        if best is None or est.value > best.value:
            best = est
    return best


@dataclass(frozen=True)
class Current:
    value: float
    low_confidence: bool
    sessions_used: int
    trend: str  # "up" | "down" | "flat" | "unknown"


def current_e1rm(sessions: list[Estimate | None]) -> Current | None:
    """sessions: one estimate per session, newest first. Sessions without one are skipped."""
    found = [e for e in sessions if e is not None]
    if not found:
        return None
    recent, prior = found[:CURRENT_SESSIONS], found[CURRENT_SESSIONS:2 * CURRENT_SESSIONS]
    value = round(median(e.value for e in recent), 1)
    trend = "unknown"
    if prior:
        change = value / median(e.value for e in prior) - 1
        trend = "up" if change > TREND_THRESHOLD else "down" if change < -TREND_THRESHOLD else "flat"
    return Current(
        value=value,
        low_confidence=len(recent) < CURRENT_SESSIONS or any(e.low_confidence for e in recent),
        sessions_used=len(recent),
        trend=trend,
    )
