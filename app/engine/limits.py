"""
Hard limits every prescription must pass (see app.engine.validation). These are the defaults;
any top-level key can be overridden by a JSON file named in LIMITS_FILE (see app.config), e.g.
{"weekly_sets_per_muscle": [4, 18]}.
"""

import json
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

# Slots whose exercises are multi-joint compounds. Everything else counts as isolation.
COMPOUND_SLOTS = {"chest_compound", "shoulder_compound", "quad_compound", "hip_hinge", "vertical_pull", "horizontal_pull"}

# Weekly volume is counted per muscle group: each working set counts once toward every group its
# slot trains. Hinges load hamstrings and glutes, so a week without the glute slot still trains glutes.
MUSCLE_GROUPS: dict[str, tuple[str, ...]] = {
    "chest_compound": ("chest",), "chest_isolation": ("chest",),
    "vertical_pull": ("back",), "horizontal_pull": ("back",),
    "shoulder_compound": ("shoulders",), "shoulder_isolation": ("shoulders",),
    "tricep_isolation": ("triceps",), "bicep": ("biceps",), "rear_delt": ("rear delts",),
    "quad_compound": ("quads",), "quad_isolation": ("quads",),
    "hip_hinge": ("hamstrings", "glutes"), "hamstring_curl": ("hamstrings",), "glute": ("glutes",),
    "calf": ("calves",), "core": ("core",),
}


def slot_kind(slot: str) -> str:
    return "compound" if slot in COMPOUND_SLOTS else "isolation"


@dataclass(frozen=True)
class Limits:
    # goal -> slot kind -> [min reps, max reps]
    rep_ranges: dict = field(default_factory=lambda: {
        "strength": {"compound": [4, 6], "isolation": [6, 12]},
        "hypertrophy": {"compound": [6, 12], "isolation": [8, 15]},
        "endurance": {"compound": [12, 20], "isolation": [12, 20]},
    })
    # goal -> [min sets, max sets] per exercise
    set_ranges: dict = field(default_factory=lambda: {
        "strength": [3, 5], "hypertrophy": [2, 4], "endurance": [2, 5],
    })
    # Implied e1RM of a prescription may be at most this multiple of the lift's current e1RM.
    max_e1rm_ratio: float = 1.05
    # slot kind -> highest target RPE
    max_target_rpe: dict = field(default_factory=lambda: {"compound": 9, "isolation": 10})
    # [min, max] working sets per muscle group per week, for groups the week trains
    weekly_sets_per_muscle: list = field(default_factory=lambda: [3, 20])
    # Hevy equipment -> load step in lbs; "default" covers anything unlisted
    load_increments: dict = field(default_factory=lambda: {"default": 5})
    barbell_compound_min_lbs: float = 45
    # Endurance holds strength: no load above the last session's top working set.
    endurance_load_can_rise: bool = False
    # A note sentence with one of these and a word naming a lift (or body part) flags it for pain.
    pain_words: list = field(default_factory=lambda: [
        "pain", "painful", "hurt", "hurts", "twinge", "twinged", "tweak", "tweaked", "strain", "strained",
        "injury", "injured", "ache", "aching", "achy", "pinch", "pinched", "sharp", "cranky",
    ])

    def reps(self, goal: str, slot: str) -> list[int]:
        return self.rep_ranges.get(goal, self.rep_ranges["endurance"])[slot_kind(slot)]

    def sets(self, goal: str) -> list[int]:
        return self.set_ranges.get(goal, self.set_ranges["endurance"])

    def increment(self, equipment: str | None) -> float:
        return self.load_increments.get(equipment or "", self.load_increments["default"])

    def summary(self, goal: str) -> dict:
        """The limits for one goal, as Claude sees them."""
        return {
            "reps": {kind: rng for kind, rng in self.rep_ranges.get(goal, self.rep_ranges["endurance"]).items()},
            "compound_slots": sorted(COMPOUND_SLOTS),
            "sets_per_exercise": self.sets(goal),
            "max_target_rpe": self.max_target_rpe,
            "max_implied_e1rm": f"{self.max_e1rm_ratio:.0%} of current e1RM; implied = load x (1 + (reps + 10 - target_rpe) / 30)",
            "weekly_sets_per_muscle": self.weekly_sets_per_muscle,
            "load_increments_lbs": self.load_increments,
            "barbell_compound_min_lbs": self.barbell_compound_min_lbs,
            **({"no_load_above_last_session": True} if goal == "endurance" and not self.endurance_load_can_rise else {}),
            "pain": "no load or implied e1RM increase on a flagged movement",
            "no_history": "the reason must name the lift the load was compared to",
        }


def load_limits(path: str = "") -> Limits:
    limits = Limits()
    if not path:
        return limits
    overrides = json.loads(Path(path).read_text(encoding="utf-8"))
    known = {f.name for f in fields(Limits)}
    unknown = set(overrides) - known
    if unknown:
        raise ValueError(f"Unknown limit(s) in {path}: {sorted(unknown)}. Known: {sorted(known)}")
    return replace(limits, **overrides)
