from datetime import date, datetime
from pydantic import BaseModel, Field


class PrescriptionIn(BaseModel):
    """One exercise's prescription, as Claude submits it to finalize_week."""
    day: str = Field(description="Day of the week, e.g. \"wednesday\".")
    slot: str = Field(description="Slot key, e.g. \"chest_compound\".")
    template_id: str = Field(description="The exercise picked for that day and slot.")
    sets: int
    reps: int
    load_lbs: float = Field(description="Load in lbs; 0 for bodyweight.")
    target_rpe: float = Field(description="Target RPE for the working sets, in steps of 0.5.")
    reason: str = Field(description="One sentence on the evidence behind these numbers, e.g. \"185 x 7, 7, 5 last session; moving to strength reps\".")


class PlannedSet(BaseModel):
    set_number: int
    reps: int | None = None
    load_lbs: float | None = None
    rpe_target: float | None = None
    duration_minutes: int | None = None
    intensity: str | None = None


class PlannedExercise(BaseModel):
    slot: str
    exercise_template_id: str
    name: str
    sets: list[PlannedSet]
    superset_id: int | None = None


class TrainingDay(BaseModel):
    day_of_week: str  # "monday" ... "sunday"
    type: str  # "upper" | "lower" | "push" | "pull" | "legs" | "rest"
    exercises: list[PlannedExercise] = []


class WeekPlan(BaseModel):
    week_number: int
    start_date: date
    goal: str
    days: list[TrainingDay]


class PlanOut(BaseModel):
    id: int
    week_number: int
    start_date: date
    goal: str
    status: str
    plan_json: WeekPlan
    trainer_notes: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class ChatMessageOut(BaseModel):
    id: int
    role: str
    content: str
    created_at: datetime

    model_config = {"from_attributes": True}


class SetHistory(BaseModel):
    reps: int
    load_kg: float
    completed: bool


class ExerciseHistoryOut(BaseModel):
    exercise_template_id: str
    exercise_name: str
    slot: str
    workout_date: date
    week_number: int
    sets_data: list[SetHistory]
    notes: str | None

    model_config = {"from_attributes": True}
