"""
MCP server: exposes the trainer to a Claude Pro chat (Claude Desktop) in place of the old
Anthropic API calls. Claude writes each week's prescriptions; every tool funnels its input through
app.services.planning, which supplies the evidence and rejects anything outside the hard limits
(app.engine.validation) or off the exercise menus.

The week renders as an MCP App (ui://trainer/week.html) inline in the chat. approve_week is
app-only (visibility=["app"]): the host hides it from the model and only the card's Approve
button can call it, which keeps "nothing writes to Hevy until explicit approval" a hard rule.
"""

import json
from datetime import date, timedelta
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations

from app.config import settings
from app.database import SessionLocal
from app.garmin.adapter import GarminError
from app.hevy.adapter import HevyClient
from app.mcp_server.instructions import GOAL_BLURBS, INSTRUCTIONS
from app.schemas import PrescriptionIn
from app.services import health, planning
from app.services.planning import PlanningError

WEEK_UI = "ui://trainer/week.html"
DAY_UI = "ui://trainer/day.html"

apps = Apps()
apps.add_html_resource(
    WEEK_UI,
    (Path(__file__).parent / "week_view.html").read_text(encoding="utf-8"),
    title="Training week",
    prefers_border=True,
)
apps.add_html_resource(
    DAY_UI,
    (Path(__file__).parent / "day_view.html").read_text(encoding="utf-8"),
    title="Today's workout",
    prefers_border=True,
)


@contextmanager
def _db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _tool_errors(fn: Callable) -> Callable:
    """Rejections go back to Claude as readable tool errors so it can correct and retry."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (PlanningError, GarminError) as e:
            raise ToolError(str(e)) from e
    return wrapper


def _json(obj: Any) -> str:
    return json.dumps(obj, indent=1, default=str)


def _week_result(db, plan, lead: str = "") -> CallToolResult:
    """Card data in structuredContent (UI only); a text summary in content for the model."""
    view = planning.plan_view(db, plan)
    text = (lead + "\n\n" if lead else "") + planning.plan_text(view)
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=view)


def _day_result(plan, day_of_week: str, last_night: dict | None, lead: str = "") -> CallToolResult:
    workout = None
    if plan:
        workout = planning.day_options(plan, day_of_week)
        day_date = workout.pop("date")
        workout["date_label"] = f"{day_date:%b} {day_date.day}"
    view = {
        "plan_id": plan.id if plan else None,
        "revision": planning.plan_revision(plan) if plan else None,
        "unpushed_changes": bool(plan and plan.plan_json.get("_unpushed_changes")),
        "workout": workout,
        "last_night": last_night,
    }
    text = (lead + "\n" if lead else "") + _json({k: view[k] for k in ("workout", "last_night")})
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=view)


READ_ONLY = ToolAnnotations(readOnlyHint=True)
EDIT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False)


# ------------------------------------------------------------------ #
# Weekly generation                                                    #
# ------------------------------------------------------------------ #

def prepare_week(notes: str = "", profile: str = "", start_date: str = "") -> str:
    """Start planning a week (Sunday to Saturday): syncs completed workouts from Hevy and creates a
    fresh draft (replacing any existing draft for that week). Returns plan_id, the goal, the limits
    every prescription must pass, the recovery block, per-day slot menus of enabled exercises (with
    optional slots marked), last_week_picks per day, and
    exercise_evidence: for each option trained in the last 8 weeks (or prescribed before), its
    sessions (planned vs done, RPE, e1RM), current e1RM with confidence and trend, notes, past
    prescriptions with their outcomes, and the engine's suggestion (a reference only).

    notes: the user's freeform notes for the week (pain, boredom, fatigue, schedule) — optional.
    profile: exercise profile name; required when profiles exist (the error lists them).
    start_date: the Sunday the week starts, YYYY-MM-DD. Leave empty for the next Sunday (today counts)
      without an approved plan. Set it only to re-plan an approved week or plan the one underway."""
    try:
        start = date.fromisoformat(start_date) if start_date else None
    except ValueError:
        raise PlanningError(f"start_date must be YYYY-MM-DD, got {start_date!r}.") from None
    with _db() as db:
        plan = planning.prepare_week(db, HevyClient(settings.hevy_api_key), notes, profile, start)
        state = planning.get_state(db)
        return _json({
            "plan_id": plan.id,
            "week_number": plan.week_number,
            "start_date": plan.plan_json["start_date"],
            "goal": state.goal,
            "goal_scheme": GOAL_BLURBS.get(state.goal),
            "calibration_weeks": state.is_cold_start,
            "profile": plan.plan_json["_generation"]["profile"],
            "notes": notes or None,
            "recovery": health.recovery_for_plan(plan.plan_json["_generation"]["profile"]),
            "limits": planning.limits().summary(state.goal),
            "exercise_evidence": planning.exercise_evidence(db, plan),
            **planning.selection_menu(db, plan),
            "next": "Call choose_exercises with picks = {day_of_week: {slot: template_id}} for every lifting day.",
        })


def choose_exercises(plan_id: int, picks: dict[str, dict[str, str]]) -> str:
    """Set the exercise for every slot of every lifting day on a draft:
    picks = {"sunday": {"chest_compound": "<template_id>", ...}, ...}. Each template_id must be an
    enabled option for that slot (from prepare_week / list_slot_options). Every required slot needs a
    pick; optional slots (optional=true in the menu) may be left out. The server orders each day and
    groups its supersets. Rejects the whole call with a list of problems if anything is off-menu. Returns the exercises to prescribe, each with
    its limits and the engine's suggestion; their evidence is in prepare_week's exercise_evidence."""
    with _db() as db:
        plan = planning.set_picks(db, planning.get_plan(db, plan_id), picks)
        return _json({
            "plan_id": plan.id,
            **planning.prescription_menu(db, plan),
            "next": "Call finalize_week with one prescription per exercise, plus trainer_notes.",
        })


def get_coaching_menu(plan_id: int) -> str:
    """Every exercise on a plan with its current prescription (or that it needs one), its limits,
    any pain flag, the engine's suggestion, whether it has usable history, and its evidence
    (sessions, RPE, e1RM, notes, past prescriptions and outcomes). Use it after a swap, or whenever
    you need the evidence again."""
    with _db() as db:
        return _json(planning.prescription_menu(db, planning.get_plan(db, plan_id), evidence=True))


def finalize_week(
    plan_id: int,
    prescriptions: list[PrescriptionIn] | None = None,
    trainer_notes: str | None = None,
    pain_flags: list[str] | None = None,
) -> CallToolResult:
    """Submit your prescriptions for the week and render it as a card for the user to approve.

    prescriptions: one entry per exercise: day, slot, template_id, sets, reps, load_lbs,
      target_rpe and reason (the evidence behind the numbers; for an exercise with no history,
      name the lift you compared it to). Entries merge with earlier calls, so after a swap send
      just that exercise. The whole week is checked at once against the limits: if anything fails,
      nothing is saved and every error comes back as {day, slot, rule, submitted, allowed, message}.
      Fix every one and call again.
    trainer_notes: 3-5 sentence trainer-voice summary of the week's changes.
    pain_flags: template_ids or slots with an active pain note; no load or implied e1RM increase is
      allowed on them. Replaces earlier flags. Flags the server finds in the notes always apply.
    Each exercise's limits (rep and set range, max RPE, max implied e1RM, load step) are in
    choose_exercises / get_coaching_menu.
    You cannot approve the week or push it to Hevy; only the user's click on the card does."""
    with _db() as db:
        entries = [e.model_dump() if isinstance(e, PrescriptionIn) else e for e in prescriptions or []]
        plan = planning.set_prescriptions(db, planning.get_plan(db, plan_id), entries, trainer_notes, pain_flags)
        return _week_result(db, plan, "Week rendered. The user approves it with the Approve button on the card.")


# ------------------------------------------------------------------ #
# Viewing / edits                                                      #
# ------------------------------------------------------------------ #

def show_week(plan_id: int | None = None) -> CallToolResult:
    """Render a week as cards (latest plan when plan_id is omitted), with the diff vs last week."""
    with _db() as db:
        return _week_result(db, planning.get_plan(db, plan_id))


def list_plans(limit: int = 8) -> str:
    """Recent plans: id, week, start date, goal, status."""
    from sqlalchemy import desc

    from app.models import WeeklyPlan

    with _db() as db:
        rows = db.query(WeeklyPlan).order_by(desc(WeeklyPlan.id)).limit(limit).all()
        return _json([
            {"plan_id": p.id, "week": p.week_number, "start_date": p.start_date, "goal": p.goal, "status": p.status}
            for p in rows
        ])


def list_slot_options(slot: str) -> str:
    """Enabled exercises (name, template_id) for a slot, e.g. "horizontal_pull"."""
    with _db() as db:
        pool = planning.enabled_pool(db)
        if slot not in pool:
            raise PlanningError(f"No enabled exercises for slot {slot!r}. Slots: {sorted(pool)}")
        return _json(pool[slot])


def swap_exercise(plan_id: int, day_of_week: str, slot: str, template_id: str) -> str:
    """Replace the exercise in one slot on one day with another enabled option for that slot.
    The new exercise has no prescription until finalize_week gives it one, and the week can't be
    approved until then. Doesn't redraw the card: finish the edits, then call finalize_week with the
    new prescriptions (it redraws), or show_week if no swap needs one."""
    with _db() as db:
        plan = planning.swap_exercise(db, planning.get_plan(db, plan_id), day_of_week, slot, template_id)
        menu = planning.prescription_menu(db, plan, evidence=True)
        item = next(i for i in menu["exercises"] if i["day"] == day_of_week.lower() and i["slot"] == slot)
        if not item.get("needs_prescription"):
            return f"{day_of_week} {slot} is already {item['name']}; nothing changed."
        return _json({
            "swapped": f"{day_of_week} {slot} is now {item['name']}. It needs a prescription: send it to finalize_week.",
            "exercise": item,
            "evidence": menu["exercise_evidence"].get(template_id, "no history in the last 8 weeks"),
        })


def move_workout(plan_id: int, from_day: str, to_day: str) -> str:
    """Move a workout to another day by swapping the two days' contents (e.g. thursday's lower
    day onto a rest friday makes thursday the rest day). Prescriptions move with their days.
    Doesn't redraw the card: call show_week once after finishing a batch of edits."""
    with _db() as db:
        plan = planning.move_workout(db, planning.get_plan(db, plan_id), from_day, to_day)
        layout = ", ".join(f"{d['day_of_week'][:3]} {d['type']}" for d in plan.plan_json["days"])
        return f"Moved. Week is now: {layout}."


def get_todays_workout() -> CallToolResult:
    """Today's workout from the approved week, its pre-computed lighter version, and how last
    night's recovery (sleep, HRV, resting heart rate) compares with the user's normal, drawn as a card.
    Use it for a morning check or when the user asks whether to go lighter today. The user switches
    with the button on the card; you can't."""
    today = date.today()
    with _db() as db:
        plan = planning.current_plan(db, today)
        profile = (plan.plan_json.get("_generation") or {}).get("profile") if plan else None
        return _day_result(plan, today.strftime("%A").lower(), health.recovery_last_night(profile))


def get_workout_history(days: int = 28, exercise: str = "") -> str:
    """The user's logged workouts from Hevy: each exercise's working sets as reps x lbs (with "@RPE"
    where logged; warm-ups left out), next to what the approved plan prescribed. Use it to see what the user actually lifted, e.g.
    when they went heavier or lighter than planned, or to answer questions about past training.

    days: how far back, 1-365. exercise: optional part of an exercise name, e.g. "bench"."""
    if not 1 <= days <= 365:
        raise PlanningError("days must be from 1 to 365.")
    with _db() as db:
        planning.sync_recent_workouts(db, HevyClient(settings.hevy_api_key), weeks_back=min(52, days // 7 + 1))
        today = date.today()
        sessions = planning.workout_history(db, today - timedelta(days=days - 1), today, exercise)
        return _json({"sessions": sessions} if sessions else {"sessions": [], "note": "Nothing logged in that range."})


def get_daily_health(start_date: str = "", end_date: str = "") -> str:
    """The user's own Garmin data per day: steps, calories burned (total/active/resting), sleep,
    HRV, resting heart rate, stress, and body battery. Not just for training: use it for any
    request that needs the user's steps, activity level, or energy burn, such as meal planning.

    Dates are YYYY-MM-DD; defaults to the last 7 days including today, 90 days at most. A day
    marked partial is today so far, so don't treat it as a full day; averages already leave it out.
    null means not recorded (watch not worn), not zero. Calories burned are the watch's estimates."""
    def _parse(value: str, name: str) -> date | None:
        try:
            return date.fromisoformat(value) if value else None
        except ValueError:
            raise GarminError(f"{name} must be YYYY-MM-DD, got {value!r}.") from None
    return _json(health.daily_health(_parse(start_date, "start_date"), _parse(end_date, "end_date")))


# ------------------------------------------------------------------ #
# App-only: the user's Approve click                                   #
# ------------------------------------------------------------------ #

def approve_week(plan_id: int, revision: str) -> CallToolResult:
    """Approve a draft and push it to Hevy, or push pending edits on an approved week.
    App-only: called by the card's button, never by the model. revision must match the plan's
    current state, so an outdated card can't push something other than what it shows."""
    with _db() as db:
        plan = planning.approve_and_push(db, HevyClient(settings.hevy_api_key), planning.get_plan(db, plan_id), revision)
        lead = "Approved and pushed to Hevy by the user."
        if replaced := plan.plan_json.get("_replaced_plans"):
            lead += (f" It replaces plan(s) {', '.join(map(str, replaced))} for the same week; their routines are still in "
                     "Hevy until the user deletes them by hand.")
        return _week_result(db, plan, lead)


def switch_workout(plan_id: int, day_of_week: str, version: str, revision: str) -> CallToolResult:
    """Switch one day to its lighter version ("lighter") or back ("planned") and update that day's
    Hevy routine. App-only: called by the card's button, never by the model."""
    if version not in ("lighter", "planned"):
        raise PlanningError("version must be 'lighter' or 'planned'.")
    with _db() as db:
        plan = planning.set_day_eased(
            db, HevyClient(settings.hevy_api_key), planning.get_plan(db, plan_id), day_of_week, version == "lighter", revision,
        )
        return _day_result(plan, day_of_week, None, f"The user switched to the {version} workout; Hevy is updated.")


def _register(fn: Callable, *, ui: str = "", app_only: bool = False, annotations: ToolAnnotations = EDIT):
    wrapped = _tool_errors(fn)
    if ui:
        apps.tool(resource_uri=ui, visibility=["app"] if app_only else None, annotations=annotations)(wrapped)
    else:
        mcp.tool(annotations=annotations)(wrapped)


# UI tools belong to the Apps extension and must be registered before the server collects it.
_register(finalize_week, ui=WEEK_UI)
_register(show_week, ui=WEEK_UI, annotations=READ_ONLY)
_register(get_todays_workout, ui=DAY_UI, annotations=READ_ONLY)
for _fn, _ui in ((approve_week, WEEK_UI), (switch_workout, DAY_UI)):
    _register(_fn, ui=_ui, app_only=True,
              annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))

mcp = MCPServer(
    "personal-trainer",
    title="AI Personal Trainer",
    instructions=INSTRUCTIONS,
    extensions=[apps],
)

# ------------------------------------------------------------------ #
# Prompts: entry points in Claude Desktop's "+" menu                   #
# ------------------------------------------------------------------ #

@mcp.prompt(title="Plan next week", description="Generate next week's training plan from your Hevy history.")
def plan_next_week(profile: str = "", notes: str = "") -> str:
    who = f"for the {profile} exercise profile" if profile.strip() else "(ask me which exercise profile if the server needs one)"
    return (
        f"Plan my next training week {who} using the personal-trainer tools. "
        f"My notes for this week: {notes.strip() or 'none'}. "
        "Follow the weekly flow: prepare_week, choose_exercises, then finalize_week with a prescription for every "
        "exercise to draw the card. "
        "Don't ask me anything else unless a tool requires it."
    )


@mcp.prompt(title="Morning check", description="Check last night's recovery and whether to go lighter today. Sync your watch first.")
def morning_check(feeling: str = "") -> str:
    return (
        "I've synced my watch. Check last night's recovery and today's workout with get_todays_workout. "
        f"How I feel: {feeling.strip() or 'not said'}. "
        "If my sleep or recovery was bad, ask me whether I want the easier version today."
    )


@mcp.prompt(title="Show this week", description="Draw the current week's plan as a card.")
def show_this_week() -> str:
    return "Show my current training week with the personal-trainer show_week tool."


@mcp.prompt(title="Change this week", description="Edit the current week (swap exercises, move days).")
def change_this_week(change: str) -> str:
    return (
        f"Change my current training week: {change.strip()}. Use the personal-trainer edit tools, "
        "then redraw the card once with show_week."
    )


_register(prepare_week)
_register(choose_exercises)
_register(get_coaching_menu, annotations=READ_ONLY)
_register(list_plans, annotations=READ_ONLY)
_register(list_slot_options, annotations=READ_ONLY)
_register(get_workout_history, annotations=READ_ONLY)
_register(get_daily_health, annotations=READ_ONLY)
_register(swap_exercise)
_register(move_workout)
