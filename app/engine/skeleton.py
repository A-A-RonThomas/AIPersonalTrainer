"""
Upper/Lower and Push/Pull/Legs slot definitions. Slots are the invariant — they define
which muscle groups must be covered each session, regardless of which schedule_type is
active. Exercise options are populated at runtime from the exercise_templates DB table
(seeded from Hevy during cold start).
"""

from dataclasses import dataclass, field


@dataclass
class SlotExercise:
    name: str
    exercise_template_id: str = ""


@dataclass
class Slot:
    key: str
    label: str
    anchor: bool = False  # anchor slots prefer the same exercise week-to-week
    options: list[SlotExercise] = field(default_factory=list)


UPPER_SLOTS: list[Slot] = [
    Slot(key="chest_compound",    label="Chest Compound",    anchor=True),
    Slot(key="vertical_pull",     label="Vertical Pull",     anchor=True),
    Slot(key="shoulder_compound", label="Shoulder Compound", anchor=True),
    Slot(key="horizontal_pull",   label="Horizontal Pull",   anchor=True),
    Slot(key="tricep_isolation",  label="Tricep Isolation"),
    Slot(key="bicep",             label="Bicep"),
    Slot(key="rear_delt",         label="Rear Delt"),
]

LOWER_SLOTS: list[Slot] = [
    Slot(key="quad_compound", label="Quad Compound",         anchor=True),
    Slot(key="hip_hinge",     label="Hip Hinge / Hamstring", anchor=True),
    Slot(key="glute",         label="Glute"),
    Slot(key="calf",          label="Calf"),
    Slot(key="core",          label="Core"),
]

PUSH_SLOTS: list[Slot] = [
    Slot(key="chest_compound",    label="Chest Compound",    anchor=True),
    Slot(key="shoulder_compound", label="Shoulder Compound", anchor=True),
    Slot(key="chest_isolation",   label="Chest Isolation"),
    Slot(key="shoulder_isolation", label="Shoulder Isolation"),
    Slot(key="tricep_isolation",  label="Tricep Isolation"),
]

PULL_SLOTS: list[Slot] = [
    Slot(key="vertical_pull",   label="Vertical Pull",   anchor=True),
    Slot(key="horizontal_pull", label="Horizontal Pull", anchor=True),
    Slot(key="bicep",           label="Bicep"),
    Slot(key="rear_delt",       label="Rear Delt"),
]

LEGS_SLOTS: list[Slot] = [
    Slot(key="quad_compound", label="Quad Compound",         anchor=True),
    Slot(key="hip_hinge",     label="Hip Hinge / Hamstring", anchor=True),
    Slot(key="glute",         label="Glute"),
    Slot(key="calf",          label="Calf"),
    Slot(key="core",          label="Core"),
]

# The active schedule_type (upper_lower | ppl) determines which of these day types
# actually appear in a given week's layout (see app.engine.split) — both sets of
# keys coexist here since the slot vocabulary (and downstream history/progression,
# which is keyed by slot, not day type) is shared across schedule types.
DAY_TYPE_SLOTS: dict[str, list[Slot]] = {
    "upper": UPPER_SLOTS,
    "lower": LOWER_SLOTS,
    "push": PUSH_SLOTS,
    "pull": PULL_SLOTS,
    "legs": LEGS_SLOTS,
}

ANCHOR_SLOTS: set[str] = {s.key for slots in DAY_TYPE_SLOTS.values() for s in slots if s.anchor}

# Slots paired into supersets. Exercises alternate back-to-back; rest comes after both.
SUPERSET_PAIRS: dict[str, list[tuple[str, str]]] = {
    "upper": [
        ("chest_compound", "vertical_pull"),      # horizontal push ↔ vertical pull
        ("shoulder_compound", "horizontal_pull"),  # vertical push ↔ horizontal pull
        ("tricep_isolation", "bicep"),             # classic arm superset
        # rear_delt is solo
    ],
    "lower": [
        ("quad_compound", "hip_hinge"),  # quad ↔ hamstring
        ("glute", "calf"),
        # core is solo
    ],
    "push": [
        ("chest_compound", "shoulder_compound"),
        ("chest_isolation", "shoulder_isolation"),
        # tricep_isolation is solo
    ],
    "pull": [
        ("vertical_pull", "horizontal_pull"),
        ("bicep", "rear_delt"),
    ],
    "legs": [
        ("quad_compound", "hip_hinge"),
        ("glute", "calf"),
        # core is solo
    ],
}


def slots_for_day(day_type: str) -> list[Slot]:
    return DAY_TYPE_SLOTS.get(day_type, [])
