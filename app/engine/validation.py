"""
Checks a whole week of Claude's prescriptions against the hard limits (app.engine.limits).
Pure: it reads only what it's given, never the database, and never changes a value — it
returns every error, each as {day, slot, rule, submitted, allowed, message}.

Per exercise:
  rep_range, set_range        – inside the goal's ranges for the slot kind (compound / isolation)
  max_target_rpe              – 9 for compounds, 10 for isolation
  load_increment, barbell_min – a multiple of the equipment's step; 45 lbs or more on a barbell compound
  max_implied_e1rm            – load x (1 + (reps + 10 - target_rpe) / 30) at most 105% of current e1RM.
                                Capping the implied e1RM rather than the load jump lets a rep-range
                                change (8 reps -> 4) carry the heavier load it should.
  endurance_load              – endurance never goes above the last session's top working load
  pain                        – no load or implied e1RM increase on a movement flagged for pain
  no_history_reason           – a loaded exercise with no recent history names its comparison lift
                                (when any lift has recent history to compare against)
Per week:
  weekly_sets                 – working sets per muscle group within [min, max] for groups trained;
                                a set counts toward every group its slot trains (hinges: hamstrings and glutes)

Prescriptions carried over from plans made before Claude prescribed (legacy) skip the
per-exercise rules but still count toward weekly volume.
"""

import re
from dataclasses import dataclass

from app.engine.e1rm import Current, load_for, set_e1rm
from app.engine.limits import MUSCLE_GROUPS, Limits, slot_kind

# Words too generic to identify a comparison lift in a reason.
GENERIC_WORDS = {
    "barbell", "dumbbell", "dumbbells", "cable", "machine", "smith", "band", "bodyweight", "weighted", "assisted",
    "seated", "standing", "single", "one", "arm", "the", "and", "with", "grip", "wide", "close", "neutral",
    "press", "exercise", "lbs", "set", "sets", "reps",
}


@dataclass
class Lift:
    """What the validator knows about one exercise from its history."""
    name: str
    equipment: str | None = None
    current: Current | None = None          # current e1RM, if it has one
    last_top_load: float | None = None      # heaviest working set of its latest session
    trained: bool = False                   # any session in the evidence window


@dataclass
class Entry:
    day: str
    slot: str
    template_id: str
    rx: dict                                # sets, reps, load_lbs, target_rpe, reason
    legacy: bool = False


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", text.lower()) if len(w) >= 3 and w not in GENERIC_WORDS}


def _error(day: str, slot: str, rule: str, submitted, allowed, message: str) -> dict:
    return {"day": day, "slot": slot, "rule": rule, "submitted": submitted, "allowed": allowed, "message": message}


def _fits(load: float, step: float) -> bool:
    return abs(load / step - round(load / step)) < 1e-9


def max_load(cap_e1rm: float, reps: int, target_rpe: float, step: float) -> float:
    """Heaviest load on the equipment's step whose implied e1RM stays within a cap."""
    return int(load_for(cap_e1rm, reps, target_rpe) // step) * step


def lift_limits(goal: str, slot: str, lift: Lift, flagged: bool, limits: Limits) -> dict:
    """One exercise's limits, worked out ahead so Claude can prescribe inside them."""
    out: dict = {
        "reps": limits.reps(goal, slot), "sets": limits.sets(goal), "max_target_rpe": limits.max_target_rpe[slot_kind(slot)],
        "load_step_lbs": limits.increment(lift.equipment),
    }
    if lift.equipment == "barbell" and slot_kind(slot) == "compound":
        out["min_load_lbs"] = limits.barbell_compound_min_lbs
    if lift.current:
        out["max_implied_e1rm"] = round(lift.current.value * limits.max_e1rm_ratio, 1)
    caps = []
    if goal == "endurance" and not limits.endurance_load_can_rise and lift.last_top_load is not None:
        caps.append(lift.last_top_load)
    if flagged and lift.last_top_load is not None:
        caps.append(lift.last_top_load)
        out["pain_flagged"] = "no load or implied e1RM increase"
        if lift.current:
            out["max_implied_e1rm"] = lift.current.value
    if caps:
        out["max_load_lbs"] = min(caps)
    if not lift.trained:
        out["no_history"] = "name the lift you compared it to in the reason"
    return out


def fit_suggestion(goal: str, slot: str, lift: Lift, flagged: bool, limits: Limits,
                   sets: int, reps: int, load: float, target_rpe: float) -> tuple[dict, list[str]]:
    """Fit the engine's reference suggestion inside every per-exercise limit, so it never breaks a rule
    Claude is held to. Only the engine's numbers are adjusted here; Claude's are only ever checked.
    Returns the fitted {sets, reps, load_lbs, target_rpe} and a note for each change."""
    lim = lift_limits(goal, slot, lift, flagged, limits)
    notes = []
    lo, hi = lim["reps"]
    if not lo <= reps <= hi:
        reps = min(max(reps, lo), hi)
        notes.append(f"reps into the {lo}-{hi} range")
    lo, hi = lim["sets"]
    if not lo <= sets <= hi:
        sets = min(max(sets, lo), hi)
        notes.append(f"sets into the {lo}-{hi} range")
    target_rpe = min(target_rpe, lim["max_target_rpe"])
    step = lim["load_step_lbs"]
    fitted = int(load // step) * step
    if load > 0:
        if "max_implied_e1rm" in lim:
            capped = max_load(lim["max_implied_e1rm"], reps, target_rpe, step)
            if capped < fitted:
                fitted = capped
                notes.append(f"load down to {capped:g} for the implied e1RM cap")
        if "max_load_lbs" in lim and fitted > lim["max_load_lbs"]:
            fitted = int(lim["max_load_lbs"] // step) * step
            notes.append(f"load down to {fitted:g}: " + ("pain flag" if flagged else "endurance never adds weight"))
        if "min_load_lbs" in lim:
            fitted = max(fitted, lim["min_load_lbs"])
    return {"sets": sets, "reps": reps, "load_lbs": fitted, "target_rpe": target_rpe}, notes


def validate_week(
    goal: str,
    entries: list[Entry],
    lifts: dict[str, Lift],
    pain: set[str],
    limits: Limits,
    check_volume: bool = True,
) -> list[dict]:
    """pain: template_ids and slots flagged for pain. lifts: by template_id, for every entry.
    check_volume=False skips weekly volume, for a week not every exercise of which has a prescription yet."""
    errors: list[dict] = []
    trained_words = {tid: words(l.name) for tid, l in lifts.items() if l.trained}

    for e in entries:
        if e.legacy:
            continue
        d, slot, rx = e.day, e.slot, e.rx
        lift = lifts.get(e.template_id) or Lift(name=e.template_id)
        kind = slot_kind(slot)
        sets, reps, load, rpe = rx["sets"], rx["reps"], rx["load_lbs"], rx["target_rpe"]
        shown = f"{sets}x{reps} @ {load:g} at RPE {rpe:g}"

        lo, hi = limits.reps(goal, slot)
        if not lo <= reps <= hi:
            errors.append(_error(d, slot, "rep_range", reps, [lo, hi], f"{goal} {kind} work is {lo}-{hi} reps."))
        lo, hi = limits.sets(goal)
        if not lo <= sets <= hi:
            errors.append(_error(d, slot, "set_range", sets, [lo, hi], f"{goal} is {lo}-{hi} sets per exercise."))
        top_rpe = limits.max_target_rpe[kind]
        if rpe > top_rpe:
            errors.append(_error(d, slot, "max_target_rpe", rpe, top_rpe, f"Target RPE tops out at {top_rpe:g} for {kind} lifts."))

        step = limits.increment(lift.equipment)
        if not _fits(load, step):
            errors.append(_error(d, slot, "load_increment", load, f"multiples of {step:g} lbs",
                                 f"{lift.name} loads go in {step:g} lb steps."))
        if lift.equipment == "barbell" and kind == "compound" and load < limits.barbell_compound_min_lbs:
            errors.append(_error(d, slot, "barbell_min", load, limits.barbell_compound_min_lbs,
                                 f"A barbell compound starts at the empty bar, {limits.barbell_compound_min_lbs:g} lbs."))

        implied = set_e1rm(load, reps, rpe) if load > 0 else None
        if implied and lift.current:
            cap = lift.current.value * limits.max_e1rm_ratio
            if implied > cap + 1e-9:
                best = max_load(cap, reps, rpe, step)
                errors.append(_error(
                    d, slot, "max_implied_e1rm", round(implied, 1), round(cap, 1),
                    f"{shown} implies an e1RM of {implied:.1f}, over {limits.max_e1rm_ratio:.0%} of the current "
                    f"{lift.current.value:g}. At {reps} reps and RPE {rpe:g} that allows up to {best:g} lbs.",
                ))

        if goal == "endurance" and not limits.endurance_load_can_rise and lift.last_top_load is not None and load > lift.last_top_load:
            errors.append(_error(d, slot, "endurance_load", load, lift.last_top_load,
                                 f"Endurance never adds weight: last session's top set was {lift.last_top_load:g} lbs."))

        if e.template_id in pain or slot in pain:
            rises = []
            if lift.last_top_load is not None and load > lift.last_top_load:
                rises.append(f"load {load:g} > last {lift.last_top_load:g}")
            if implied and lift.current and implied > lift.current.value + 1e-9:
                rises.append(f"implied e1RM {implied:.1f} > current {lift.current.value:g}")
            if rises:
                errors.append(_error(d, slot, "pain", shown, "no increase", f"{lift.name} is flagged for pain: {'; '.join(rises)}."))

        # Only when some lift has history to compare against (a first-ever week has none).
        others = set().union(*(w for tid, w in trained_words.items() if tid != e.template_id))
        if not lift.trained and load > 0 and others:
            if not words(rx.get("reason", "")) & others:
                errors.append(_error(d, slot, "no_history_reason", rx.get("reason"), "name the comparison lift",
                                     f"{lift.name} has no recent history: name the lift its load was worked out from."))

    if not check_volume:
        return errors
    volume: dict[str, int] = {}
    for e in entries:
        for group in MUSCLE_GROUPS.get(e.slot, ()):
            volume[group] = volume.get(group, 0) + e.rx["sets"]
    lo, hi = limits.weekly_sets_per_muscle
    for group, total in sorted(volume.items()):
        if not lo <= total <= hi:
            errors.append(_error("week", group, "weekly_sets", total, [lo, hi], f"{group} gets {total} working sets this week; keep it {lo}-{hi}."))
    return errors


# Body-part words in a pain note, and the slots that load them.
BODY_PARTS = {
    "shoulder": {"shoulder_compound", "shoulder_isolation", "rear_delt", "chest_compound"},
    "rotator": {"shoulder_compound", "shoulder_isolation", "rear_delt", "chest_compound"},
    "chest": {"chest_compound", "chest_isolation"}, "pec": {"chest_compound", "chest_isolation"},
    "elbow": {"tricep_isolation", "bicep"}, "tricep": {"tricep_isolation"}, "bicep": {"bicep"},
    "wrist": {"bicep", "tricep_isolation"},
    "back": {"hip_hinge", "horizontal_pull"}, "lat": {"vertical_pull", "horizontal_pull"},
    "knee": {"quad_compound", "quad_isolation"}, "quad": {"quad_compound", "quad_isolation"},
    "hamstring": {"hip_hinge", "hamstring_curl"},
    "hip": {"hip_hinge", "glute", "quad_compound", "hamstring_curl", "quad_isolation"},
    "glute": {"glute", "hip_hinge"},
    "calf": {"calf"}, "achilles": {"calf"}, "ankle": {"calf", "quad_compound"},
    "abs": {"core"}, "core": {"core"}, "neck": {"shoulder_compound", "horizontal_pull"},
}


def _stems(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z]+", text.lower()):
        out.add(w)
        if w.endswith("s"):
            out.add(w[:-1])
    return out


def scan_pain(week_notes: str, exercise_notes: dict[str, str], exercises: dict[str, tuple[str, str]],
              pain_words: list[str]) -> dict[str, str]:
    """Flags from notes: {template_id or slot: why}. exercise_notes: the latest Hevy note per template_id.
    exercises: {template_id: (name, slot)} on the plan. A sentence needs a pain word and a lift or body part."""
    hurt = set(pain_words)
    flags: dict[str, str] = {}
    for tid, note in exercise_notes.items():
        if note and _stems(note) & hurt:
            flags[tid] = f"Hevy note: {note.strip()[:120]}"
    for sentence in re.split(r"[.!?;\n]+", week_notes or ""):
        stems = _stems(sentence)
        if not stems & hurt:
            continue
        why = f"week notes: {sentence.strip()[:120]}"
        for tid, (name, _slot) in exercises.items():
            if words(name) & stems:
                flags.setdefault(tid, why)
        for part, slots in BODY_PARTS.items():
            if part in stems:
                for slot in slots:
                    flags.setdefault(slot, why)
    return flags
