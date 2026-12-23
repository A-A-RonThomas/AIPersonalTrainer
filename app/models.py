from datetime import date, datetime
from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class ProgramState(Base):
    __tablename__ = "program_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    goal: Mapped[str] = mapped_column(String(20))  # "endurance" | "strength"
    schedule_type: Mapped[str] = mapped_column(String(20), default="upper_lower")  # "upper_lower" | "ppl"
    training_days_per_week: Mapped[int] = mapped_column(Integer)
    current_week: Mapped[int] = mapped_column(Integer, default=1)
    is_cold_start: Mapped[bool] = mapped_column(default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    goal_line_start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    goal_line_rate: Mapped[float | None] = mapped_column(Float, nullable=True)


class WeeklyPlan(Base):
    __tablename__ = "weekly_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    week_number: Mapped[int] = mapped_column(Integer)
    start_date: Mapped[date] = mapped_column(Date)
    goal: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | approved
    plan_json: Mapped[dict] = mapped_column(JSONB)  # full plan object
    trainer_notes: Mapped[str | None] = mapped_column(Text)  # Claude's explanation of changes
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)

    chat_messages: Mapped[list["ChatMessage"]] = relationship(back_populates="plan", order_by="ChatMessage.created_at")


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("weekly_plans.id"))
    role: Mapped[str] = mapped_column(String(20))  # "user" | "assistant"
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    plan: Mapped["WeeklyPlan"] = relationship(back_populates="chat_messages")


class ExerciseTemplate(Base):
    """Hevy exercise templates, classified into PPL slots by muscle group."""
    __tablename__ = "exercise_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    template_id: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    slot: Mapped[str] = mapped_column(String(100))
    primary_muscle: Mapped[str | None] = mapped_column(String(100))
    secondary_muscles: Mapped[list] = mapped_column(JSONB, default=list)
    category: Mapped[str | None] = mapped_column(String(100))
    equipment: Mapped[str | None] = mapped_column(String(50))  # Hevy's "equipment" field, e.g. "barbell", "none"
    enabled: Mapped[bool] = mapped_column(default=True)  # user opt-out — excluded from rotation/selection when false


class ExerciseProfile(Base):
    """Named snapshot of which ExerciseTemplate rows are enabled — a lightweight stand-in
    for per-user exercise selection (e.g. "mine" vs "wife's") until real multi-user support
    exists. Loading a profile overwrites the live ExerciseTemplate.enabled flags; it doesn't
    create a separate exercise pool."""
    __tablename__ = "exercise_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    enabled_template_ids: Mapped[list] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class BodyWeight(Base):
    __tablename__ = "body_weight"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, unique=True)
    weight_lbs: Mapped[float] = mapped_column(Float, nullable=False)
    logged_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ExerciseHistory(Base):
    """One row per exercise per completed Hevy workout session."""
    __tablename__ = "exercise_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    exercise_template_id: Mapped[str] = mapped_column(String(100))
    exercise_name: Mapped[str] = mapped_column(String(200))
    slot: Mapped[str] = mapped_column(String(100))  # e.g. "chest_compound"
    workout_date: Mapped[date] = mapped_column(Date)
    week_number: Mapped[int] = mapped_column(Integer)
    sets_data: Mapped[list] = mapped_column(JSONB)  # [{reps, load_lbs, completed, set_type, rpe}]; rpe None when not logged
    notes: Mapped[str | None] = mapped_column(Text)  # the exercise's note on that workout in Hevy
    hevy_workout_id: Mapped[str | None] = mapped_column(String(100))
    eased: Mapped[bool] = mapped_column(default=False, server_default="false")  # done as the lighter version; not evaluated


class Prescription(Base):
    """One of Claude's prescriptions as it was made — with the evidence it saw and the engine's
    suggestion — and, once the session is synced from Hevy, what actually happened."""
    __tablename__ = "prescriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rx_id: Mapped[str] = mapped_column(String(32), unique=True)  # the "id" in plan_json's _prescription
    plan_id: Mapped[int] = mapped_column(ForeignKey("weekly_plans.id", ondelete="CASCADE"))
    day_of_week: Mapped[str] = mapped_column(String(10))
    slot: Mapped[str] = mapped_column(String(100))
    exercise_template_id: Mapped[str] = mapped_column(String(100))
    exercise_name: Mapped[str] = mapped_column(String(200))
    sets: Mapped[int] = mapped_column(Integer)
    reps: Mapped[int] = mapped_column(Integer)
    load_lbs: Mapped[float] = mapped_column(Float)
    target_rpe: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(Text)
    evidence: Mapped[dict] = mapped_column(JSONB, default=dict)  # exercise_evidence for it, when prescribed
    engine_suggestion: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    history_id: Mapped[int | None] = mapped_column(ForeignKey("exercise_history.id", ondelete="SET NULL"), nullable=True)
    outcome: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
