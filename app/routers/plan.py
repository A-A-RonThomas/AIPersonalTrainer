import json
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import desc
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.claude_layer.trainer import assign_weights, explain_plan, review_progression, select_exercises
from app.templating import templates
from app.config import settings
from app.database import get_db
from app.engine.evaluation import build_eval_map
from app.engine.progression import get_scheme
from app.engine.split import labeled_split
from app.hevy.adapter import HevyClient
from app.models import ExerciseHistory, ExerciseProfile, ExerciseTemplate, ProgramState, WeeklyPlan
from app.routers.exercises import apply_profile

router = APIRouter()


def _sync_recent_workouts(db: Session, hevy: HevyClient, weeks_back: int = 5) -> int:
    """Pull recent completed workouts from Hevy and upsert into ExerciseHistory."""
    cutoff = date.today() - timedelta(weeks=weeks_back)

    plans = (
        db.query(WeeklyPlan)
        .filter(WeeklyPlan.status == "approved")
        .order_by(WeeklyPlan.start_date)
        .all()
    )
    week_ranges = [
        (p.start_date, p.start_date + timedelta(days=7), p.week_number)
        for p in plans
    ]

    def _week_num(d: date) -> int:
        for start, end, wn in week_ranges:
            if start <= d < end:
                return wn
        return 0

    template_slot_map = {t.template_id: t.slot for t in db.query(ExerciseTemplate).all()}

    synced = 0
    page = 1
    done = False

    while not done:
        data = hevy.get_workouts(page=page, page_size=10)
        batch = data.get("workouts", [])
        if not batch:
            break

        for workout in batch:
            date_str = (workout.get("start_time") or "")[:10]
            if not date_str:
                continue
            workout_date = date.fromisoformat(date_str)
            if workout_date < cutoff:
                done = True
                break

            wn = _week_num(workout_date)
            for ex in workout.get("exercises", []):
                tid = ex.get("exercise_template_id", "")
                slot = template_slot_map.get(tid)
                if not slot or slot == "running":
                    continue
                sets_data = [
                    {
                        "reps": s.get("reps") or 0,
                        "load_lbs": round(((s.get("weight_kg") or 0) * 2.2046) / 5) * 5,
                        "completed": True,
                    }
                    for s in ex.get("sets", [])
                    if s.get("type") == "normal"
                ]
                existing = db.query(ExerciseHistory).filter(
                    ExerciseHistory.exercise_template_id == tid,
                    ExerciseHistory.hevy_workout_id == workout.get("id"),
                ).first()
                if existing:
                    existing.week_number = wn
                    existing.sets_data = sets_data
                    flag_modified(existing, "sets_data")
                else:
                    db.add(ExerciseHistory(
                        exercise_template_id=tid,
                        exercise_name=ex.get("title", ""),
                        slot=slot,
                        workout_date=workout_date,
                        week_number=wn,
                        sets_data=sets_data,
                        hevy_workout_id=workout.get("id"),
                    ))
                    synced += 1
        page += 1

    db.commit()
    return synced


def _get_state(db: Session) -> ProgramState:
    state = db.query(ProgramState).first()
    if not state:
        raise HTTPException(status_code=400, detail="Program not initialized. Run /init first.")
    return state


def _next_monday() -> date:
    today = date.today()
    days_ahead = (7 - today.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return today + timedelta(days=days_ahead)


def _build_plan_shell(state: ProgramState, week_number: int, start_date: date) -> dict:
    """Build a plan with days/types but no exercises — Claude fills those in."""
    split = labeled_split(state.schedule_type, state.training_days_per_week)
    return {
        "week_number": week_number,
        "start_date": start_date.isoformat(),
        "goal": state.goal,
        "days": [
            {"day_of_week": d["day_of_week"], "type": d["type"], "exercises": []}
            for d in split
        ],
    }


def _default_sets_cold_start(slot: str, goal: str) -> list[dict]:
    """Starting set/rep scheme for exercises with no history yet — bottom of the active scheme's rep band."""
    is_compound = slot.endswith("_compound") or slot in ("hip_hinge", "vertical_pull", "horizontal_pull")
    sets = 3 if (goal == "hypertrophy" or is_compound) else 2
    rep_min = get_scheme(goal).rep_min
    return [{"set_number": i + 1, "reps": rep_min, "load_lbs": 0, "rpe_target": 8} for i in range(sets)]


def _fill_sets(plan: dict, id_map: dict, slot_map: dict, goal: str) -> dict:
    """Apply progression decisions to set prescriptions."""
    for day in plan["days"]:
        if day["type"] == "rest":
            continue
        exercises = []
        for ex in day["exercises"]:
            tid = ex.get("exercise_template_id", "")
            slot = ex.get("slot", "")

            decision = id_map.get(tid) or slot_map.get(slot)
            if decision and decision.new_load_lbs > 0:
                sets = [
                    {"set_number": i + 1, "reps": decision.new_reps, "load_lbs": decision.new_load_lbs, "rpe_target": 8}
                    for i in range(decision.new_sets)
                ]
                ex["sets"] = sets
                ex["_progression"] = {"action": decision.action, "reason": decision.reason}
            else:
                ex["sets"] = _default_sets_cold_start(slot, goal)

            exercises.append(ex)
        day["exercises"] = exercises
    return plan


def _build_history_context(
    history: list,
    plan: dict,
    id_map: dict,
    slot_map: dict,
) -> dict:
    """Build per-slot history + deterministic suggestions for Claude's weight assignment."""
    from collections import defaultdict

    by_slot: dict = defaultdict(list)
    for h in history:
        by_slot[h.slot].append(h)

    context: dict = {}

    # Populate sessions for slots that have history
    for slot, rows in by_slot.items():
        recent = sorted(rows, key=lambda r: r.week_number, reverse=True)[:4]
        context[slot] = {
            "sessions": [
                {
                    "week": r.week_number,
                    "exercise": r.exercise_name,
                    "sets": r.sets_data,
                }
                for r in recent
            ],
            "deterministic_suggestion": None,
        }

    # Attach deterministic suggestions to every slot used in the plan
    for day in plan.get("days", []):
        for ex in day.get("exercises", []):
            slot = ex.get("slot", "")
            tid = ex.get("exercise_template_id", "")
            if slot not in context:
                context[slot] = {"sessions": [], "deterministic_suggestion": None}
            decision = id_map.get(tid) or slot_map.get(slot)
            if decision:
                context[slot]["deterministic_suggestion"] = {
                    "action": decision.action,
                    "new_load_lbs": decision.new_load_lbs,
                    "reason": decision.reason,
                }

    return context


def _fix_day_rearrangement(original_plan: dict, updated_plan: dict) -> dict:
    """
    Safety net for day rearrangements: if Claude changed day types but left exercises
    on the wrong day (a workout day with no exercises, or exercises on a rest day),
    redistribute exercises to match the new type assignments.
    Only activates when types changed AND workout days are missing exercises.
    """
    orig_days = {d["day_of_week"]: d for d in original_plan.get("days", [])}
    updated_days = updated_plan.get("days", [])

    # Only act if any day type changed
    type_changed = any(
        orig_days.get(d["day_of_week"], {}).get("type") != d.get("type")
        for d in updated_days
    )
    if not type_changed:
        return updated_plan

    # Only act if workout days are missing exercises (Claude didn't move them)
    new_workout_days = [d for d in updated_days if d.get("type") != "rest"]
    if not any(not d.get("exercises") for d in new_workout_days):
        return updated_plan

    # Collect original exercises grouped by day type, in Mon–Sun order
    dow_order = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    orig_by_type: dict[str, list] = {}
    for dow in dow_order:
        d = orig_days.get(dow, {})
        t = d.get("type", "rest")
        if t != "rest" and d.get("exercises"):
            orig_by_type.setdefault(t, []).append(d["exercises"])

    # Assign exercises to new workout days in order, only filling gaps
    usage: dict[str, int] = {}
    for day in updated_days:
        t = day.get("type", "rest")
        if t == "rest":
            day["exercises"] = []
            continue
        if not day.get("exercises"):
            idx = usage.get(t, 0)
            pool = orig_by_type.get(t, [])
            if idx < len(pool):
                day["exercises"] = pool[idx]
        usage[t] = usage.get(t, 0) + 1

    return updated_plan


def _assign_superset_ids(plan: dict) -> dict:
    """Group exercises into superset pairs based on slot pairings. Reorders exercises so pairs are adjacent."""
    from app.engine.skeleton import SUPERSET_PAIRS

    for day in plan["days"]:
        if day["type"] == "rest":
            continue
        pairs = SUPERSET_PAIRS.get(day["type"], [])
        slot_to_superset: dict[str, int] = {}
        for i, (slot_a, slot_b) in enumerate(pairs, start=1):
            slot_to_superset[slot_a] = i
            slot_to_superset[slot_b] = i

        for ex in day["exercises"]:
            ex["superset_id"] = slot_to_superset.get(ex.get("slot"))

        # Reorder so superset pairs are adjacent, solo exercises last
        grouped: dict[int, list] = {}
        solo = []
        for ex in day["exercises"]:
            sid = ex.get("superset_id")
            if sid is not None:
                grouped.setdefault(sid, []).append(ex)
            else:
                solo.append(ex)
        ordered = []
        for sid in sorted(grouped.keys()):
            ordered.extend(grouped[sid])
        ordered.extend(solo)
        day["exercises"] = ordered

    return plan


def _validate_no_empty_workout_days(plan: dict) -> None:
    """
    Hevy rejects a routine with an empty exercises array outright (400 "Array must
    contain at least 1 element(s)"). That's much easier to diagnose here, at generation
    time with the day/type in hand, than as a raw Hevy error at approval time.
    """
    empty_days = [
        f"{day['day_of_week']} ({day['type']})"
        for day in plan.get("days", [])
        if day["type"] != "rest" and not day.get("exercises")
    ]
    if empty_days:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Plan generation produced day(s) with no exercises: {', '.join(empty_days)}. "
                "This usually means a slot has no classified exercise_template in the DB — "
                "re-run cold-start (/setup) to reclassify from your current Hevy exercise templates."
            ),
        )


def _previous_exercises(db: Session) -> dict[str, str]:
    """Get last week's exercise choices per slot."""
    last_plan = db.query(WeeklyPlan).filter(
        WeeklyPlan.status == "approved"
    ).order_by(desc(WeeklyPlan.week_number)).first()

    if not last_plan:
        return {}

    result = {}
    for day in last_plan.plan_json.get("days", []):
        for ex in day.get("exercises", []):
            result[ex["slot"]] = ex["name"]
    return result


@router.get("/", response_class=HTMLResponse)
async def index(request: Request, db: Session = Depends(get_db)):
    all_plans = db.query(WeeklyPlan).order_by(desc(WeeklyPlan.week_number)).all()
    state = db.query(ProgramState).first()
    profiles = db.query(ExerciseProfile).order_by(ExerciseProfile.name).all()
    return templates.TemplateResponse(request, "index.html", {
        "plan": all_plans[0] if all_plans else None,
        "all_plans": all_plans,
        "state": state,
        "profiles": profiles,
    })


@router.post("/generate", response_class=HTMLResponse)
async def generate_plan(request: Request, db: Session = Depends(get_db)):
    state = _get_state(db)
    form = await request.form()
    notes = form.get("notes", "")

    profile_id = form.get("profile_id")
    if profile_id:
        profile = db.query(ExerciseProfile).filter(ExerciseProfile.id == int(profile_id)).first()
        if not profile:
            raise HTTPException(status_code=400, detail="Selected exercise profile no longer exists")
        apply_profile(db, profile)
        db.flush()

    week_number = state.current_week
    start_date = _next_monday()

    # Sync last week's completed workouts from Hevy before evaluating
    hevy = HevyClient(settings.hevy_api_key)
    _sync_recent_workouts(db, hevy)

    # Get rolling history for eval
    history = db.query(ExerciseHistory).filter(
        ExerciseHistory.week_number >= week_number - 4
    ).all()
    id_map, slot_map, id_alt_map, slot_alt_map = build_eval_map(history, state.goal)

    # Build slot_exercises from DB templates — only exercises the user hasn't opted out of
    db_templates = db.query(ExerciseTemplate).filter(ExerciseTemplate.enabled.is_(True)).all()
    slot_exercises: dict[str, list[dict]] = {}
    for t in db_templates:
        slot_exercises.setdefault(t.slot, []).append({"name": t.name, "template_id": t.template_id})

    # Build plan: shell → Claude selects lifting exercises → fill sets
    shell = _build_plan_shell(state, week_number, start_date)
    prev_exercises = _previous_exercises(db)

    plan_with_exercises = select_exercises(shell, slot_exercises, prev_exercises, notes)
    id_map, slot_map = review_progression(
        plan_with_exercises, id_map, slot_map, id_alt_map, slot_alt_map, history, notes,
    )
    plan = _fill_sets(plan_with_exercises, id_map, slot_map, state.goal)
    plan = _assign_superset_ids(plan)

    history_context = _build_history_context(history, plan, id_map, slot_map)
    plan = assign_weights(plan, history_context, notes)

    _validate_no_empty_workout_days(plan)

    trainer_notes = explain_plan(plan, {k: v.__dict__ for k, v in id_map.items()}, notes)

    weekly_plan = WeeklyPlan(
        week_number=week_number,
        start_date=start_date,
        goal=state.goal,
        status="draft",
        plan_json=plan,
        trainer_notes=trainer_notes,
    )
    db.add(weekly_plan)
    db.commit()
    db.refresh(weekly_plan)

    return templates.TemplateResponse(request, "week.html", {
        "plan": weekly_plan,
        "messages": [],
    })


@router.get("/plan/{plan_id}", response_class=HTMLResponse)
async def view_plan(plan_id: int, request: Request, db: Session = Depends(get_db)):
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == plan_id).first()
    if not plan:
        raise HTTPException(status_code=404)

    prev_plan = db.query(WeeklyPlan).filter(
        WeeklyPlan.week_number == plan.week_number - 1,
        WeeklyPlan.status == "approved",
    ).first()

    return templates.TemplateResponse(request, "week.html", {
        "plan": plan,
        "prev_plan": prev_plan,
        "messages": plan.chat_messages,
    })


@router.post("/plan/{plan_id}/approve")
async def approve_plan(plan_id: int, request: Request, db: Session = Depends(get_db)):
    from datetime import datetime
    from fastapi.responses import RedirectResponse

    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == plan_id).first()
    if not plan:
        raise HTTPException(status_code=404)
    if plan.status == "approved":
        raise HTTPException(status_code=400, detail="Already approved")

    from sqlalchemy.orm.attributes import flag_modified

    hevy = HevyClient(settings.hevy_api_key)
    existing_ids = plan.plan_json.get("hevy_routine_ids", {})
    results = hevy.push_plan(plan.plan_json, routine_ids=existing_ids)

    plan.status = "approved"
    plan.approved_at = datetime.utcnow()

    # Store routine IDs keyed by day_of_week for future updates. Hevy's POST /routines
    # wraps the created routine in a list ({"routine": [{...}]}), but PUT /routines/{id}
    # (used when a routine already exists for that day) returns it unwrapped
    # ({"routine": {...}}) — handle both shapes rather than assuming a list.
    def _routine_id(result: dict) -> str | None:
        routine = result.get("routine")
        if isinstance(routine, list):
            return routine[0]["id"] if routine else None
        if isinstance(routine, dict):
            return routine.get("id")
        return None

    routine_ids = {}
    for r in results:
        rid = _routine_id(r["result"])
        if rid:
            routine_ids[r["day"]] = rid
    updated = dict(plan.plan_json)
    updated["hevy_routine_ids"] = routine_ids
    plan.plan_json = updated
    flag_modified(plan, "plan_json")

    # Delete previous week's Hevy routines if they exist
    prev_plan = db.query(WeeklyPlan).filter(
        WeeklyPlan.week_number == plan.week_number - 1,
        WeeklyPlan.status == "approved",
    ).first()
    if prev_plan and prev_plan.plan_json:
        for rid in prev_plan.plan_json.get("hevy_routine_ids", {}).values():
            if rid:
                try:
                    hevy.delete_routine(rid)
                except ValueError:
                    pass  # already deleted or not found — don't block approval

    state = _get_state(db)
    state.current_week += 1
    if state.is_cold_start and state.current_week > 2:
        state.is_cold_start = False

    db.commit()

    return RedirectResponse(url=f"/plan/{plan_id}", status_code=303)
