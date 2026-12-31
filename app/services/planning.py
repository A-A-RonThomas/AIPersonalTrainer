"""
Deterministic plan building, shared by the MCP tools and the web routes.

A draft plan is built in steps, each driven by one MCP tool call:
  1. prepare_week       -> sync Hevy, create a draft holding only the day skeleton
  2. set_picks          -> Claude's exercise choice per (day, slot), validated against the enabled pool
  3. set_prescriptions  -> Claude's sets, reps, load, target RPE and reason for every exercise, and trainer notes

Claude's prescription for an exercise is stored verbatim on it as "_prescription", and its sets are
derived from that by rebuild(). The week is checked as a whole before anything is saved: every
error comes back at once, nothing is changed silently, and a plan is approvable only once every
exercise has a prescription that passed. The engine's own decision is kept beside it ("_engine")
as a reference. Nothing reaches Hevy until the user approves the card.
"""

import json
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import mean

import httpx
from sqlalchemy import desc
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.engine.e1rm import current_e1rm, session_e1rm, working_sets
from app.engine.evaluation import Prescriptions, build_eval_map
from app.engine.limits import Limits, load_limits
from app.engine.progression import TRANSITION_RPE, ProgressionDecision, round5
from app.engine.skeleton import ANCHOR_SLOTS, DAY_TYPE_SLOTS, SUPERSET_PAIRS, slot_order
from app.engine.split import DAYS_OF_WEEK, date_of, labeled_split, week_start
from app.engine.validation import Entry, Lift, fit_suggestion, lift_limits, scan_pain, validate_week
from app.hevy.adapter import LIGHT_MARK, HevyClient
from app.models import ExerciseHistory, ExerciseProfile, ExerciseTemplate, Prescription, ProgramState, WeeklyPlan

HISTORY_WEEKS = 4
ENGINE_RPE = TRANSITION_RPE  # the effort the engine's reference suggestions are priced at
EVIDENCE_WEEKS = 8  # how far back prepare_week's per-exercise evidence reaches
SYNC_WEEKS = EVIDENCE_WEEKS + 1
NOTE_CHARS = 200
ROUTINE_TITLE_WEEK = re.compile(r"^W(\d+) ")  # "W18 Lower — Dec 8", as titled by the Hevy adapter
TITLE_MATCH_DAYS = 14  # how far from its plan's start a workout's title week is still believed
# Statuses of plans that were pushed to Hevy, so sessions logged from them are scored against them.
# Approving a re-plan of a week marks the plan it replaces "superseded"; only one plan per week is approved.
PUSHED = ("approved", "superseded")
# Sanity bounds on a prescription's numbers: (low, high, whole numbers only).
PRESCRIPTION_BOUNDS = {"sets": (1, 10, True), "reps": (1, 50, True), "load_lbs": (0, 1500, False), "target_rpe": (5, 10, False)}
REASON_CHARS = 300
PAIN_NOTE_DAYS = 14  # a Hevy exercise note this recent still counts as a pain flag
PAST_PRESCRIPTIONS = 4  # per exercise, in prepare_week's evidence
NOT_LOGGED_AFTER_DAYS = 2  # a prescription with no session this long after its day reads "not_logged"
_limits: Limits | None = None


def limits() -> Limits:
    global _limits
    if _limits is None:
        _limits = load_limits(settings.limits_file)
    return _limits


class PlanningError(ValueError):
    """A request the engine refuses — returned to Claude as a tool error so it can correct itself."""


class PrescriptionError(PlanningError):
    """A week of prescriptions that didn't pass. Carries every error, each as
    {day, slot, rule, submitted, allowed, message}."""

    def __init__(self, errors: list[dict]):
        self.errors = errors
        super().__init__(
            f"Rejected, nothing saved: {len(errors)} error(s). Fix every one and call finalize_week again.\n"
            + json.dumps(errors, indent=1, default=str)
        )


# ------------------------------------------------------------------ #
# State / lookups                                                      #
# ------------------------------------------------------------------ #

def get_state(db: Session) -> ProgramState:
    state = db.query(ProgramState).first()
    if not state:
        raise PlanningError("Program not initialized — run setup and cold start in the web app first.")
    return state


def get_plan(db: Session, plan_id: int | None = None) -> WeeklyPlan:
    q = db.query(WeeklyPlan)
    plan = q.filter(WeeklyPlan.id == plan_id).first() if plan_id else q.order_by(desc(WeeklyPlan.id)).first()
    if not plan:
        raise PlanningError(f"No plan found{f' with id {plan_id}' if plan_id else ''}.")
    return plan


def previous_approved(db: Session, plan: WeeklyPlan) -> WeeklyPlan | None:
    """The approved week before this one."""
    return (
        db.query(WeeklyPlan)
        .filter(WeeklyPlan.status == "approved", WeeklyPlan.start_date < plan.start_date)
        .order_by(desc(WeeklyPlan.start_date), desc(WeeklyPlan.id))
        .first()
    )


def resolve_start(db: Session, start_date: date | None = None) -> date:
    """The Sunday a new plan starts on. Default: the first Sunday from today on that has no
    approved plan yet. An explicit date can re-plan a week, or plan the one already underway."""
    today = date.today()
    if start_date is None:
        taken = {p.start_date for p in db.query(WeeklyPlan).filter(WeeklyPlan.status == "approved")}
        start = week_start(today + timedelta(days=6))
        while start in taken:
            start += timedelta(days=7)
        return start
    earliest, latest = week_start(today), week_start(today) + timedelta(weeks=4)
    if start_date != week_start(start_date):
        raise PlanningError(f"Weeks start on Sunday. {start_date} is a {start_date:%A}; its week starts {week_start(start_date)}.")
    if not earliest <= start_date <= latest:
        raise PlanningError(f"start_date must be a Sunday from {earliest} to {latest}.")
    return start_date


def enabled_pool(db: Session) -> dict[str, list[dict]]:
    """{slot: [{name, template_id}]} — only exercises the user hasn't opted out of."""
    pool: dict[str, list[dict]] = defaultdict(list)
    for t in (
        db.query(ExerciseTemplate)
        .filter(ExerciseTemplate.enabled.is_(True), ExerciseTemplate.slot != "running")
        .order_by(ExerciseTemplate.name)
    ):
        pool[t.slot].append({"name": t.name, "template_id": t.template_id})
    return dict(pool)


def history_for(db: Session, week_number: int) -> list[ExerciseHistory]:
    """Eased sessions are left out: fewer sets on a bad day says nothing for or against progressing."""
    return db.query(ExerciseHistory).filter(
        ExerciseHistory.week_number >= week_number - HISTORY_WEEKS, ExerciseHistory.eased.is_(False),
    ).all()


def prescriptions_for(db: Session) -> Prescriptions:
    """{(week_number, template_id): (prescribed reps, load, goal)} from approved plans — the rep target each
    logged session is scored against (Hevy records only what was actually done)."""
    rx: Prescriptions = {}
    for p in db.query(WeeklyPlan).filter(WeeklyPlan.status.in_(PUSHED)):
        for d in p.plan_json.get("days", []):
            for ex in d.get("exercises", []):
                if ex.get("sets") and ex["sets"][0].get("reps"):
                    first = ex["sets"][0]
                    rx.setdefault((p.week_number, ex["exercise_template_id"]), (first["reps"], first.get("load_lbs") or 0, p.goal))
    return rx


def planned_by_week(db: Session) -> dict[tuple[int, str], str]:
    """{(week_number, template_id): "3x7 @ 185"} from approved plans."""
    planned: dict[tuple[int, str], str] = {}
    for p in db.query(WeeklyPlan).filter(WeeklyPlan.status.in_(PUSHED)).order_by(WeeklyPlan.id):
        for d in p.plan_json.get("days", []):
            for ex in d.get("exercises", []):
                sets = ex.get("_full_sets") or ex.get("sets") or []
                if sets and sets[0].get("reps"):
                    planned[(p.week_number, ex["exercise_template_id"])] = f"{len(sets)}x{sets[0]['reps']} @ {sets[0].get('load_lbs') or 0}"
    return planned


def done_text(sets_data: list[dict]) -> str:
    """Working sets as "7x185 @8": warm-ups and drop sets left out, "@" only where RPE was logged."""
    return ", ".join(
        f"{s.get('reps') or 0}x{s.get('load_lbs') or 0}" + (f" @{s['rpe']:g}" if s.get("rpe") is not None else "")
        for s in working_sets(sets_data)
    )


def workout_history(db: Session, start: date, end: date, exercise: str = "") -> list[dict]:
    """Logged sessions, oldest first, each next to what the approved plan prescribed for it."""
    planned = planned_by_week(db)
    q = db.query(ExerciseHistory).filter(ExerciseHistory.workout_date >= start, ExerciseHistory.workout_date <= end)
    if exercise.strip():
        q = q.filter(ExerciseHistory.exercise_name.ilike(f"%{exercise.strip()}%"))
    return [
        {
            "date": r.workout_date.isoformat(),
            "week": r.week_number or None,
            "exercise": r.exercise_name,
            "done": done_text(r.sets_data),
            "planned": planned.get((r.week_number, r.exercise_template_id)),
            **({"lighter_day": True} if r.eased else {}),
        }
        for r in q.order_by(ExerciseHistory.workout_date, ExerciseHistory.id)
    ]


def lifting_days(plan_json: dict) -> list[dict]:
    return [d for d in plan_json["days"] if d["type"] in DAY_TYPE_SLOTS]


# ------------------------------------------------------------------ #
# Hevy sync                                                            #
# ------------------------------------------------------------------ #

def hevy_sets(exercise: dict) -> list[dict]:
    """A Hevy workout exercise's sets as stored: every set, with its Hevy type and RPE.
    RPE stays None when it wasn't logged — never guessed. Hevy marks every set completed."""
    return [
        {
            "reps": s.get("reps") or 0,
            "load_lbs": round(((s.get("weight_kg") or 0) * 2.2046) / 5) * 5,
            "completed": True,
            "set_type": s.get("type") or "normal",
            "rpe": s.get("rpe"),
        }
        for s in exercise.get("sets", [])
    ]


def needs_backfill(db: Session) -> bool:
    """History synced before set types and RPE were stored."""
    return any(r.sets_data and "set_type" not in r.sets_data[0] for r in db.query(ExerciseHistory))


def _mark_backfilled(db: Session) -> None:
    """Rows Hevy no longer returns can't be refreshed. They were synced as normal sets only, with no RPE."""
    for r in db.query(ExerciseHistory):
        if r.sets_data and "set_type" not in r.sets_data[0]:
            r.sets_data = [{**st, "set_type": "normal", "rpe": None} for st in r.sets_data]
            flag_modified(r, "sets_data")


def sync_recent_workouts(db: Session, hevy: HevyClient, weeks_back: int | None = SYNC_WEEKS) -> int:
    """Pull completed workouts from Hevy and upsert into ExerciseHistory. weeks_back=None syncs
    the whole account, which also refreshes rows stored before set types and RPE were kept."""
    cutoff = date.today() - timedelta(weeks=weeks_back) if weeks_back is not None else date.min

    pushed = db.query(WeeklyPlan).filter(WeeklyPlan.status.in_(PUSHED)).order_by(
        WeeklyPlan.start_date, WeeklyPlan.week_number,
    ).all()
    # A superseded plan's routines may still have been used, so its title still counts.
    starts = {p.week_number: p.start_date for p in pushed}
    plans = [p for p in pushed if p.status == "approved"]

    def _week_num(d: date, title: str) -> int:
        """Workouts are scored against the plan they were done from. The title says which, and
        holds when a session is done outside its planned week; otherwise go by date."""
        m = ROUTINE_TITLE_WEEK.match(title)
        if m and int(m[1]) in starts and abs((d - starts[int(m[1])]).days) <= TITLE_MATCH_DAYS:
            return int(m[1])
        # Re-planned weeks overlap: the latest plan covering the date is the one that replaced the rest.
        for p in reversed(plans):
            if p.start_date <= d < p.start_date + timedelta(days=7):
                return p.week_number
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
            start_time = workout.get("start_time")
            if not start_time:
                continue
            # Hevy reports UTC; an evening session belongs to the local day.
            workout_date = datetime.fromisoformat(start_time).astimezone().date()
            if workout_date < cutoff:
                done = True
                break
            title = workout.get("title") or ""
            wn = _week_num(workout_date, title)
            eased = bool(ROUTINE_TITLE_WEEK.match(title)) and LIGHT_MARK in title
            for ex in workout.get("exercises", []):
                tid = ex.get("exercise_template_id", "")
                slot = template_slot_map.get(tid)
                if not slot or slot == "running":
                    continue
                sets_data = hevy_sets(ex)
                notes = (ex.get("notes") or "").strip() or None
                existing = db.query(ExerciseHistory).filter(
                    ExerciseHistory.exercise_template_id == tid,
                    ExerciseHistory.hevy_workout_id == workout.get("id"),
                ).first()
                if existing:
                    existing.week_number = wn
                    existing.workout_date = workout_date
                    existing.eased = eased
                    existing.notes = notes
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
                        eased=eased,
                        notes=notes,
                    ))
                    synced += 1
        # Hevy errors on a page past the last one.
        if page >= data.get("page_count", page + 1):
            break
        page += 1

    if weeks_back is None:
        _mark_backfilled(db)
    db.flush()
    link_outcomes(db)
    db.commit()
    return synced


# ------------------------------------------------------------------ #
# Step 1: prepare                                                      #
# ------------------------------------------------------------------ #

def previous_picks(db: Session) -> dict[str, list[dict]]:
    """Last approved week's exercises per day: {day: [{slot, name, template_id}]}. Kept per day because
    the same slot can hold a different lift on each day (deadlift on Monday, RDL on Thursday). The slot
    is the exercise's current one, so a lift that has since moved slot shows where it can be picked now."""
    last = db.query(WeeklyPlan).filter(WeeklyPlan.status == "approved").order_by(desc(WeeklyPlan.week_number)).first()
    if not last:
        return {}
    current = {t.template_id: t.slot for t in db.query(ExerciseTemplate)}
    return {
        day["day_of_week"]: [
            {"slot": current.get(ex["exercise_template_id"], ex["slot"]), "name": ex["name"],
             "template_id": ex["exercise_template_id"]}
            for ex in day["exercises"]
        ]
        for day in lifting_days(last.plan_json)
    }


def resolve_profile(db: Session, profile_name: str) -> ExerciseProfile | None:
    """Profiles exist → one must be named, so a plan never silently uses the wrong person's pool."""
    profiles = db.query(ExerciseProfile).order_by(ExerciseProfile.name).all()
    if not profiles:
        return None
    names = [p.name for p in profiles]
    if not profile_name:
        raise PlanningError(f"Exercise profiles exist — ask the user which one to plan for: {names}")
    match = next((p for p in profiles if p.name.lower() == profile_name.strip().lower()), None)
    if not match:
        raise PlanningError(f"No profile named {profile_name!r}. Available: {names}")
    return match


def prepare_week(
    db: Session, hevy: HevyClient, notes: str, profile_name: str, start_date: date | None = None,
) -> WeeklyPlan:
    from app.routers.exercises import apply_profile

    state = get_state(db)
    start = resolve_start(db, start_date)
    profile = resolve_profile(db, profile_name)
    if profile:
        apply_profile(db, profile)
        db.flush()

    sync_recent_workouts(db, hevy, weeks_back=None if needs_backfill(db) else SYNC_WEEKS)

    # One draft per week: regenerating replaces the previous draft rather than piling up.
    for stale in db.query(WeeklyPlan).filter(
        WeeklyPlan.week_number == state.current_week, WeeklyPlan.status == "draft",
    ):
        db.query(Prescription).filter(Prescription.plan_id == stale.id).delete()
        db.delete(stale)

    split = labeled_split(state.schedule_type, state.training_days_per_week)
    plan_json = {
        "week_number": state.current_week,
        "start_date": start.isoformat(),
        "goal": state.goal,
        "days": [{"day_of_week": d["day_of_week"], "type": d["type"], "exercises": []} for d in split],
        "_generation": {"stage": "select", "notes": notes or "", "profile": profile.name if profile else None},
    }
    plan = WeeklyPlan(
        week_number=state.current_week,
        start_date=start,
        goal=state.goal,
        status="draft",
        plan_json=plan_json,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def selection_menu(db: Session, plan: WeeklyPlan) -> dict:
    """What Claude needs to pick exercises: each lifting day's slots and their enabled options."""
    pool = enabled_pool(db)
    days = []
    for day in lifting_days(plan.plan_json):
        days.append({
            "day_of_week": day["day_of_week"],
            "type": day["type"],
            "slots": [
                {
                    "slot": s.key,
                    "label": s.label,
                    "anchor": s.key in ANCHOR_SLOTS,
                    **({"optional": True, "on_by_default": s.default} if s.optional else {}),
                    "options": pool.get(s.key, []),
                }
                for s in DAY_TYPE_SLOTS[day["type"]]
            ],
        })
    return {"days": days, "last_week_picks": previous_picks(db)}


def exercise_evidence(db: Session, plan: WeeklyPlan, only: set[str] | None = None, past: bool = True) -> dict[str, dict]:
    """{template_id: evidence} for every enabled option on this plan's lifting days that was trained in
    the last EVIDENCE_WEEKS: sessions newest first (planned vs done, RPE, session e1RM), current e1RM
    with confidence and trend, the user's notes, and the engine's suggestion, which is a reference only.
    past adds each exercise's recent prescriptions with their outcomes. Options missing from it have no
    history in that window and no past prescriptions."""
    pool = enabled_pool(db)
    slots = {s.key for day in lifting_days(plan.plan_json) for s in DAY_TYPE_SLOTS[day["type"]]}
    names = {o["template_id"]: o["name"] for slot in slots for o in pool.get(slot, [])}
    slot_of = {o["template_id"]: slot for slot in slots for o in pool.get(slot, [])}
    if only is not None:
        names = {tid: name for tid, name in names.items() if tid in only}
    equipment = {t.template_id: t.equipment for t in db.query(ExerciseTemplate)}
    since = plan.start_date - timedelta(weeks=EVIDENCE_WEEKS)
    rows: dict[str, list[ExerciseHistory]] = defaultdict(list)
    for r in (
        db.query(ExerciseHistory)
        .filter(ExerciseHistory.exercise_template_id.in_(list(names)), ExerciseHistory.workout_date >= since)
        .order_by(desc(ExerciseHistory.workout_date), desc(ExerciseHistory.id))
    ):
        rows[r.exercise_template_id].append(r)
    planned = planned_by_week(db)
    ctx = EvalContext(db, plan.plan_json)
    lifts = lift_context(db, plan, set(names))
    pain = pain_flags(db, plan, plan.plan_json)
    prior = past_prescriptions(db, set(names), exclude_plan=plan.id) if past else {}

    out: dict[str, dict] = {}
    for tid in sorted(set(rows) | set(prior)):
        history = rows.get(tid, [])
        sessions, estimates = [], []
        for r in history:
            est = session_e1rm(r.sets_data, equipment.get(tid))
            estimates.append(est)
            sessions.append({
                "date": r.workout_date.isoformat(),
                "done": done_text(r.sets_data),
                **({"planned": planned[(r.week_number, tid)]} if (r.week_number, tid) in planned else {}),
                **({"e1rm": est.value} if est else {}),
                **({"e1rm_low_confidence": True} if est and est.low_confidence else {}),
                **({"lighter_day": True} if r.eased else {}),
                **({"note": r.notes[:NOTE_CHARS]} if r.notes else {}),
            })
        current = current_e1rm(estimates)
        entry: dict = {"name": names[tid], "sessions": sessions}
        if tid in prior:
            entry["past_prescriptions"] = prior[tid]
        if current:
            entry["e1rm"] = {
                "current": current.value, "confidence": "low" if current.low_confidence else "normal",
                "trend": current.trend, "sessions_used": current.sessions_used,
            }
        else:
            entry["e1rm"] = {"current": None, "why": "bodyweight" if equipment.get(tid) == "none"
                             else "no load logged" if history else "no sessions in the last 8 weeks"}
        if ctx.id_map.get(tid) is not None:
            flagged = bool(pain.get(tid) or pain.get(slot_of[tid]))
            entry["engine_suggestion"] = {"reference_only": True, **ctx.suggestion(tid, slot_of[tid], lifts[tid], flagged)}
        out[tid] = entry
    return out


# ------------------------------------------------------------------ #
# Prescription records and outcomes                                    #
# ------------------------------------------------------------------ #

def _rx_text(sets: int, reps: int, load: float, rpe: float | None = None) -> str:
    return f"{sets}x{reps} @ {load:g}" + (f", RPE {rpe:g}" if rpe is not None else "")


def past_prescriptions(db: Session, template_ids: set[str], exclude_plan: int | None = None) -> dict[str, list[dict]]:
    """{template_id: [newest first]} from pushed plans: what was prescribed, why, and what happened."""
    out: dict[str, list[dict]] = defaultdict(list)
    pairs = (
        db.query(Prescription, WeeklyPlan)
        .join(WeeklyPlan, WeeklyPlan.id == Prescription.plan_id)
        .filter(WeeklyPlan.status.in_(PUSHED), Prescription.exercise_template_id.in_(list(template_ids)))
        .all()
    )
    pairs.sort(key=lambda pair: (date_of(pair[1].start_date, pair[0].day_of_week), pair[0].id), reverse=True)
    for rx, plan in pairs:
        if plan.id == exclude_plan or len(out[rx.exercise_template_id]) >= PAST_PRESCRIPTIONS:
            continue
        engine = rx.engine_suggestion
        differs = engine and (engine["sets"], engine["reps"], engine["load_lbs"]) != (rx.sets, rx.reps, rx.load_lbs)
        out[rx.exercise_template_id].append({
            "planned_for": date_of(plan.start_date, rx.day_of_week).isoformat(),
            "prescribed": _rx_text(rx.sets, rx.reps, rx.load_lbs, rx.target_rpe),
            "reason": rx.reason,
            **({"engine": _rx_text(engine["sets"], engine["reps"], engine["load_lbs"])} if differs else {}),
            "outcome": rx.outcome or {"status": "not logged yet"},
            **({"superseded_plan": True} if plan.status == "superseded" else {}),
        })
    return dict(out)


def record_prescriptions(db: Session, plan: WeeklyPlan) -> None:
    """Keep the prescriptions table in step with the plan. A new prescription is stored with the
    evidence as it stands now and the engine's suggestion; one that only moved days keeps its record;
    one no longer on the plan (swapped out or replaced) is dropped."""
    live: dict[str, tuple[str, dict, dict]] = {}
    for d in lifting_days(plan.plan_json):
        for e in d["exercises"]:
            rx = e.get("_prescription")
            if rx and rx.get("id"):
                live[rx["id"]] = (d["day_of_week"], e, rx)
    rows = {r.rx_id: r for r in db.query(Prescription).filter(Prescription.plan_id == plan.id)}
    for rid, row in rows.items():
        if rid not in live:
            db.delete(row)
    new = {rid: v for rid, v in live.items() if rid not in rows}
    evidence = exercise_evidence(db, plan, {e["exercise_template_id"] for _, e, _ in new.values()}, past=False) if new else {}
    for rid, (day, e, rx) in live.items():
        if rid in rows:
            rows[rid].day_of_week = day
            continue
        tid = e["exercise_template_id"]
        db.add(Prescription(
            rx_id=rid, plan_id=plan.id, day_of_week=day, slot=e["slot"], exercise_template_id=tid, exercise_name=e["name"],
            sets=rx["sets"], reps=rx["reps"], load_lbs=rx["load_lbs"], target_rpe=rx["target_rpe"], reason=rx["reason"],
            evidence=evidence.get(tid) or {"no_history": True}, engine_suggestion=e.get("_engine"),
        ))


def outcome_of(rx: Prescription, h: ExerciseHistory, equipment: str | None) -> dict:
    """What happened against a prescription: reps hit or missed, actual vs target RPE, and the e1RM
    change from the one it was prescribed against."""
    work = working_sets(h.sets_data)
    top = max((st.get("load_lbs") or 0 for st in work), default=0)
    at_load = [st for st in work if round5(st.get("load_lbs") or 0) == round5(rx.load_lbs)]
    rpes = [st["rpe"] for st in work if st.get("rpe") is not None]
    est = session_e1rm(h.sets_data, equipment)
    before = ((rx.evidence or {}).get("e1rm") or {}).get("current")
    out: dict = {"date": h.workout_date.isoformat(), "done": done_text(h.sets_data)}
    if h.eased:
        out["status"] = "lighter_day"
    elif round5(top) != round5(rx.load_lbs):
        out["status"] = "different_load"
    else:
        short = sum(1 for st in at_load if (st.get("reps") or 0) < rx.reps) + max(0, rx.sets - len(at_load))
        out["status"] = "hit" if short == 0 else "missed"
        if short:
            out["sets_short"] = short
    out["actual_rpe"] = round(mean(rpes), 1) if rpes else None
    if rpes:
        out["rpe_vs_target"] = round(out["actual_rpe"] - rx.target_rpe, 1)
    if est:
        out["session_e1rm"] = est.value
        if before:
            out["e1rm_change"] = round(est.value - before, 1)
    return out


def link_outcomes(db: Session) -> None:
    """Match each pushed plan's prescriptions to the synced sessions done from that plan (same week
    number, the nearest date to the planned day, each session used once) and store the outcome."""
    equipment = {t.template_id: t.equipment for t in db.query(ExerciseTemplate)}
    pairs = (
        db.query(Prescription, WeeklyPlan)
        .join(WeeklyPlan, WeeklyPlan.id == Prescription.plan_id)
        .filter(WeeklyPlan.status.in_(PUSHED))
        .all()
    )
    by_plan: dict[int, tuple[WeeklyPlan, list[Prescription]]] = {}
    for rx, plan in pairs:
        by_plan.setdefault(plan.id, (plan, []))[1].append(rx)
    for plan, rxs in by_plan.values():
        sessions: dict[str, list[ExerciseHistory]] = defaultdict(list)
        for h in db.query(ExerciseHistory).filter(
            ExerciseHistory.week_number == plan.week_number,
            ExerciseHistory.exercise_template_id.in_([r.exercise_template_id for r in rxs]),
        ):
            sessions[h.exercise_template_id].append(h)
        used: set[int] = set()
        for rx in sorted(rxs, key=lambda r: (date_of(plan.start_date, r.day_of_week), r.id)):
            planned = date_of(plan.start_date, rx.day_of_week)
            options = [h for h in sessions[rx.exercise_template_id] if h.id not in used]
            match = min(options, key=lambda h: (abs((h.workout_date - planned).days), h.id), default=None)
            if match:
                used.add(match.id)
                rx.history_id, rx.outcome = match.id, outcome_of(rx, match, equipment.get(rx.exercise_template_id))
            elif planned < date.today() - timedelta(days=NOT_LOGGED_AFTER_DAYS):
                rx.history_id, rx.outcome = None, {"status": "not_logged"}
            else:
                rx.history_id, rx.outcome = None, None


# ------------------------------------------------------------------ #
# Rebuild: derive every set from stored inputs                         #
# ------------------------------------------------------------------ #

class EvalContext:
    """The engine's decisions for this plan's week — a reference shown beside Claude's prescriptions."""

    def __init__(self, db: Session, plan_json: dict):
        self.history = history_for(db, plan_json["week_number"])
        templates = db.query(ExerciseTemplate).all()
        self.equipment = {t.template_id: t.equipment for t in templates}
        self.names = {t.template_id: t.name for t in templates}
        slots = {t.template_id: t.slot for t in templates}
        # The slot-level decision comes from the slot's most recent session (see evaluation._latest).
        self.slot_source: dict[str, str] = {}
        for h in sorted(self.history, key=lambda h: (h.week_number, h.workout_date)):
            self.slot_source[h.slot] = h.exercise_template_id
        self.goal = plan_json["goal"]
        self.prescriptions = prescriptions_for(db)
        self.id_map, self.slot_map = build_eval_map(self.history, self.goal, self.prescriptions, limits(), slots)

    def borrows_from_slot(self, tid: str, slot: str) -> bool:
        """An exercise with no history of its own takes the weight of the slot's last exercise only
        when both use the same equipment. Cable crunch weight on a hanging knee raise, or cable
        fly weight on dumbbells, is wrong; those get no engine suggestion instead."""
        source = self.slot_source.get(slot)
        mine = self.equipment.get(tid)
        return bool(source and mine and mine != "none" and self.equipment.get(source) == mine)

    def decision(self, tid: str, slot: str) -> ProgressionDecision | None:
        if self.id_map.get(tid) is not None:
            return self.id_map[tid]
        return self.slot_map.get(slot) if self.borrows_from_slot(tid, slot) else None

    def suggestion(self, tid: str, slot: str, lift: Lift, flagged: bool) -> dict | None:
        """The engine's decision as a prescription at RPE 8, fitted inside every per-exercise limit."""
        d = self.decision(tid, slot)
        if d is None:
            return None
        rx, notes = fit_suggestion(self.goal, slot, lift, flagged, limits(), d.new_sets, d.new_reps, d.new_load_lbs,
                                   ENGINE_RPE)
        reason = d.reason
        if self.id_map.get(tid) is None:
            reason += f" (from {self.names.get(self.slot_source[slot], 'the slot')}, the slot's last exercise)"
        if notes:
            reason += "; fitted to the limits: " + ", ".join(notes)
        return {**rx, "action": d.action, "reason": reason}


def legacy_prescription(ex: dict) -> dict | None:
    """Plans made before Claude prescribed carry engine-built sets; read them as that exercise's prescription."""
    full = ex.get("_full_sets") or ex.get("sets") or []
    if not full:
        return None
    first = full[0]
    reason = (ex.get("_progression") or {}).get("reason") or ("starting load inferred" if ex.get("_cold_start") else "carried over")
    return {
        "sets": len(full), "reps": first.get("reps") or 0, "load_lbs": first.get("load_lbs") or 0,
        "target_rpe": first.get("rpe_target") or 8, "reason": reason, "legacy": True,
    }


def prescription_of(ex: dict) -> dict | None:
    return ex.get("_prescription") or (None if "_prescription" in ex else legacy_prescription(ex))


def _assign_supersets(day: dict) -> None:
    """Order the day by its slot order and group the default superset pairs. A superset sits where
    its first slot falls; a pair with only one of its slots on the day runs solo; solo lifts keep their
    place (a heavy squat and deadlift stay first, not pushed behind the supersets)."""
    order = {slot: i for i, slot in enumerate(slot_order(day["type"]))}
    present = {ex["slot"] for ex in day["exercises"]}
    pairs = [p for p in SUPERSET_PAIRS.get(day["type"], []) if all(slot in present for slot in p)]
    group = {slot: i for i, pair in enumerate(pairs) for slot in pair}

    def position(ex: dict) -> tuple[int, int]:
        slot = ex["slot"]
        first = min(order.get(s, len(order)) for s in pairs[group[slot]]) if slot in group else order.get(slot, len(order))
        return first, order.get(slot, len(order))

    day["exercises"].sort(key=position)
    ids: dict[int, int] = {}
    for ex in day["exercises"]:
        g = group.get(ex["slot"])
        ex["superset_id"] = ids.setdefault(g, len(ids) + 1) if g is not None else None


def lighter_sets(sets: list[dict]) -> list[dict]:
    """Same weight and reps, one set fewer (never below one)."""
    return sets[:max(1, len(sets) - 1)]


def _restore_full(day: dict) -> None:
    for ex in day["exercises"]:
        ex["sets"] = ex.pop("_full_sets", ex["sets"])


def _apply_easing(day: dict) -> None:
    """Expects full sets in place. Keeps them alongside so the day can be switched back."""
    for ex in day["exercises"]:
        ex.pop("_full_sets", None)
        if day.get("eased"):
            ex["_full_sets"] = ex["sets"]
            ex["sets"] = lighter_sets(ex["sets"])


def rebuild(db: Session, plan: WeeklyPlan, plan_json: dict) -> EvalContext:
    """Derive every exercise's sets from its stored prescription (none yet: no sets) and refresh
    the engine's reference suggestion beside it. Mutates plan_json."""
    ctx = EvalContext(db, plan_json)
    lifts = lift_context(db, plan, {e["exercise_template_id"] for d in lifting_days(plan_json) for e in d["exercises"]})
    pain = pain_flags(db, plan, plan_json)
    plan_json.pop("_review", None)
    plan_json.pop("_cold_start_loads", None)
    for day in plan_json["days"]:
        if day["type"] not in DAY_TYPE_SLOTS:
            day["exercises"] = []
            continue
        for ex in day["exercises"]:
            ex["_prescription"] = prescription_of(ex)
            ex.pop("_progression", None)
            ex.pop("_cold_start", None)
            rx = ex["_prescription"]
            ex["sets"] = [
                {"set_number": i + 1, "reps": rx["reps"], "load_lbs": rx["load_lbs"], "rpe_target": rx["target_rpe"]}
                for i in range(rx["sets"])
            ] if rx else []
            tid = ex["exercise_template_id"]
            ex["_engine"] = ctx.suggestion(tid, ex["slot"], lifts[tid], bool(pain.get(tid) or pain.get(ex["slot"])))
        _apply_easing(day)
        _assign_supersets(day)
    return ctx


def _editable(plan: WeeklyPlan) -> None:
    if plan.status == "superseded":
        raise PlanningError(f"Plan {plan.id} was replaced by a later plan for the same week and can't be changed.")


def _set_stage(plan_json: dict) -> None:
    """ready once every exercise has a prescription; prescribe until then."""
    gen = plan_json.setdefault("_generation", {})
    if gen.get("stage") != "select":
        done = all(ex.get("_prescription") for d in lifting_days(plan_json) for ex in d["exercises"])
        gen["stage"] = "ready" if done else "prescribe"


def _save(db: Session, plan: WeeklyPlan, plan_json: dict) -> None:
    if plan.status == "approved":
        plan_json["_unpushed_changes"] = True
    plan.plan_json = plan_json
    flag_modified(plan, "plan_json")
    record_prescriptions(db, plan)
    db.commit()
    db.refresh(plan)


def _copy(plan: WeeklyPlan) -> dict:
    import json
    return json.loads(json.dumps(plan.plan_json, default=str))


# ------------------------------------------------------------------ #
# Step 2: picks                                                        #
# ------------------------------------------------------------------ #

def set_picks(db: Session, plan: WeeklyPlan, picks: dict[str, dict[str, str]]) -> WeeklyPlan:
    """picks: {day_of_week: {slot: template_id}} covering every lifting day."""
    if plan.status != "draft":
        raise PlanningError("Plan is already approved — use swap_exercise for changes.")
    pool = enabled_pool(db)
    by_id = {o["template_id"]: (slot, o["name"]) for slot, opts in pool.items() for o in opts}
    plan_json = _copy(plan)
    # Picking again keeps a prescription where the exercise didn't change.
    kept = {(d["day_of_week"], e["slot"], e["exercise_template_id"]): e.get("_prescription")
            for d in lifting_days(plan_json) for e in d["exercises"]}

    errors = []
    for day in lifting_days(plan_json):
        dow = day["day_of_week"]
        day_picks = {k: v for k, v in (picks.get(dow) or {}).items()}
        exercises = []
        for s in DAY_TYPE_SLOTS[day["type"]]:
            tid = day_picks.pop(s.key, None)
            if not tid:
                if pool.get(s.key) and not s.optional:
                    errors.append(f"{dow}: missing pick for slot {s.key}")
                continue
            hit = by_id.get(tid)
            if not hit or hit[0] != s.key:
                errors.append(f"{dow}/{s.key}: {tid!r} is not an enabled option for that slot")
                continue
            exercises.append({"slot": s.key, "exercise_template_id": tid, "name": hit[1], "sets": [],
                              "_prescription": kept.get((dow, s.key, tid))})
        for extra in day_picks:
            errors.append(f"{dow}: {extra!r} is not a slot on a {day['type']} day")
        if not exercises:
            errors.append(f"{dow}: no exercises — a {day['type']} day can't be empty (Hevy rejects it)")
        day["exercises"] = exercises
    unknown_days = set(picks) - {d["day_of_week"] for d in lifting_days(plan_json)}
    if unknown_days:
        errors.append(f"not lifting days this week: {sorted(unknown_days)}")
    if errors:
        raise PlanningError("Picks rejected, nothing saved:\n- " + "\n- ".join(errors))

    plan_json["_generation"]["stage"] = "prescribe"
    rebuild(db, plan, plan_json)
    _set_stage(plan_json)
    _save(db, plan, plan_json)
    return plan


def lift_context(db: Session, plan: WeeklyPlan, template_ids: set[str]) -> dict[str, Lift]:
    """What the validator needs about each exercise: current e1RM, last top load, recent history."""
    equipment = {t.template_id: t.equipment for t in db.query(ExerciseTemplate)}
    names = {t.template_id: t.name for t in db.query(ExerciseTemplate)}
    since = plan.start_date - timedelta(weeks=EVIDENCE_WEEKS)
    rows: dict[str, list[ExerciseHistory]] = defaultdict(list)
    for r in (
        db.query(ExerciseHistory)
        .filter(ExerciseHistory.workout_date >= since)
        .order_by(desc(ExerciseHistory.workout_date), desc(ExerciseHistory.id))
    ):
        rows[r.exercise_template_id].append(r)
    lifts = {}
    for tid in set(template_ids) | set(rows):
        history = rows.get(tid, [])
        top = [st.get("load_lbs") or 0 for st in working_sets(history[0].sets_data)] if history else []
        lifts[tid] = Lift(
            name=names.get(tid, tid), equipment=equipment.get(tid),
            current=current_e1rm([session_e1rm(r.sets_data, equipment.get(tid)) for r in history]),
            last_top_load=max(top) if top else None,
            trained=bool(history),
        )
    return lifts


def pain_flags(db: Session, plan: WeeklyPlan, plan_json: dict) -> dict[str, str]:
    """{template_id or slot: why} — the flags Claude set, plus any the notes raise (those can't be removed):
    the week's notes, and each plan exercise's latest Hevy note from the last PAIN_NOTE_DAYS."""
    exercises = {e["exercise_template_id"]: (e["name"], e["slot"]) for d in lifting_days(plan_json) for e in d["exercises"]}
    since = plan.start_date - timedelta(days=PAIN_NOTE_DAYS)
    latest: dict[str, str] = {}
    for r in (
        db.query(ExerciseHistory)
        .filter(ExerciseHistory.exercise_template_id.in_(list(exercises)), ExerciseHistory.workout_date >= since)
        .order_by(ExerciseHistory.workout_date, ExerciseHistory.id)
    ):
        latest[r.exercise_template_id] = r.notes or ""
    flags = scan_pain((plan_json.get("_generation") or {}).get("notes", ""), latest, exercises, limits().pain_words)
    for key in plan_json.get("_pain_flags") or []:
        flags.setdefault(key, "flagged by Claude")
    return flags


def week_entries(plan_json: dict) -> list[Entry]:
    return [
        Entry(d["day_of_week"], e["slot"], e["exercise_template_id"], rx, legacy=bool(rx.get("legacy")))
        for d in lifting_days(plan_json) for e in d["exercises"] if (rx := prescription_of(e))
    ]


def check_week(db: Session, plan: WeeklyPlan, plan_json: dict) -> list[dict]:
    entries = week_entries(plan_json)
    lifts = lift_context(db, plan, {e.template_id for e in entries})
    # Weekly volume is only knowable once every exercise has a prescription.
    complete = len(entries) == sum(len(d["exercises"]) for d in lifting_days(plan_json))
    return validate_week(plan_json["goal"], entries, lifts, set(pain_flags(db, plan, plan_json)), limits(),
                         check_volume=complete)


def trained_recently(db: Session, plan: WeeklyPlan) -> set[str]:
    """Template ids with a session in the evidence window. Anything else has no usable history."""
    since = plan.start_date - timedelta(weeks=EVIDENCE_WEEKS)
    return {tid for (tid,) in db.query(ExerciseHistory.exercise_template_id).filter(ExerciseHistory.workout_date >= since)}


def prescription_menu(db: Session, plan: WeeklyPlan, evidence: bool = False) -> dict:
    """Every exercise on the plan: its current prescription (or that it needs one), the engine's
    reference suggestion, and whether it has usable history. evidence=True adds exercise_evidence
    for the plan's exercises."""
    recent = trained_recently(db, plan)
    tids = {e["exercise_template_id"] for d in lifting_days(plan.plan_json) for e in d["exercises"]}
    lifts = lift_context(db, plan, tids)
    pain = pain_flags(db, plan, plan.plan_json)
    items = []
    for day in lifting_days(plan.plan_json):
        for ex in day["exercises"]:
            tid = ex["exercise_template_id"]
            item = {"day": day["day_of_week"], "slot": ex["slot"], "template_id": tid, "name": ex["name"]}
            if tid not in recent:
                item["no_history"] = True
            flagged = pain.get(tid) or pain.get(ex["slot"])
            if flagged:
                item["pain_flag"] = flagged
            item["limits"] = lift_limits(plan.goal, ex["slot"], lifts[tid], bool(flagged), limits())
            if ex.get("_engine"):
                item["engine_suggestion"] = {"reference_only": True, **ex["_engine"]}
            rx = prescription_of(ex)
            item.update({"current": rx} if rx else {"needs_prescription": True})
            items.append(item)
    out = {"goal": plan.goal, "limits": limits().summary(plan.goal), "pain_flags": pain, "exercises": items}
    if evidence:
        out["exercise_evidence"] = exercise_evidence(db, plan, {i["template_id"] for i in items})
    return out


# ------------------------------------------------------------------ #
# Step 3: prescriptions                                                #
# ------------------------------------------------------------------ #

def _error(day: str, slot: str, rule: str, submitted, allowed, message: str) -> dict:
    return {"day": day, "slot": slot, "rule": rule, "submitted": submitted, "allowed": allowed, "message": message}


def _parse_prescription(entry: dict, day: str, slot: str) -> tuple[dict, list[dict]]:
    """An entry's numbers and reason, or the errors in them. Values are never adjusted."""
    rx, errors = {}, []
    for field, (low, high, whole) in PRESCRIPTION_BOUNDS.items():
        value = entry.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(_error(day, slot, "invalid_value", value, "a number", f"{field} must be a number."))
            continue
        if whole and value != int(value):
            errors.append(_error(day, slot, "invalid_value", value, "a whole number", f"{field} must be a whole number."))
            continue
        if field == "target_rpe" and value * 2 != int(value * 2):
            errors.append(_error(day, slot, "invalid_value", value, "steps of 0.5", "target_rpe goes in steps of 0.5."))
            continue
        if not low <= value <= high:
            errors.append(_error(day, slot, "out_of_bounds", value, [low, high], f"{field} must be from {low} to {high}."))
            continue
        rx[field] = int(value) if whole else value
    reason = entry.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        errors.append(_error(day, slot, "missing_reason", reason, "a sentence", "Every prescription needs a reason."))
    elif len(reason.strip()) > REASON_CHARS:
        errors.append(_error(day, slot, "reason_too_long", len(reason.strip()), REASON_CHARS, f"Keep the reason under {REASON_CHARS} characters."))
    else:
        rx["reason"] = reason.strip()
    return rx, errors


def set_prescriptions(
    db: Session, plan: WeeklyPlan, entries: list[dict] | None, trainer_notes: str | None,
    pain: list[str] | None = None,
) -> WeeklyPlan:
    """Merge Claude's prescriptions into the plan, then check the whole week: every exercise must end up
    with exactly one prescription that passes every limit. Any error rejects the call with all of them,
    and nothing is saved. pain: template_ids or slots to flag for pain (replaces earlier flags; flags
    raised by the notes always apply)."""
    _editable(plan)
    plan_json = _copy(plan)
    if plan_json.get("_generation", {}).get("stage") == "select":
        raise PlanningError("Pick exercises first (choose_exercises).")
    planned = {(d["day_of_week"], e["slot"]): e for d in lifting_days(plan_json) for e in d["exercises"]}
    errors, staged = [], {}

    for entry in entries or []:
        day, slot = str(entry.get("day") or "").strip().lower(), str(entry.get("slot") or "")
        ex = planned.get((day, slot))
        if ex is None:
            errors.append(_error(day, slot, "unknown_slot", f"{day}/{slot}", sorted(f"{d}/{s}" for d, s in planned),
                                 f"{day} {slot} is not an exercise on this plan."))
            continue
        if (day, slot) in staged:
            errors.append(_error(day, slot, "duplicate", f"{day}/{slot}", "one entry per exercise",
                                 f"{day} {slot} has more than one entry."))
            continue
        staged[(day, slot)] = None
        if entry.get("template_id") != ex["exercise_template_id"]:
            errors.append(_error(day, slot, "exercise_mismatch", entry.get("template_id"), ex["exercise_template_id"],
                                 f"{day} {slot} is {ex['name']}. To change the exercise, use swap_exercise."))
            continue
        rx, problems = _parse_prescription(entry, day, slot)
        errors.extend(problems)
        staged[(day, slot)] = rx if not problems else None

    for (day, slot), ex in planned.items():
        if (day, slot) not in staged and not prescription_of(ex):
            errors.append(_error(day, slot, "missing", None, "one entry", f"{day} {slot} ({ex['name']}) needs a prescription."))
    if pain is not None:
        known = {key for d, s in planned for key in (s, planned[(d, s)]["exercise_template_id"])}
        for key in pain:
            if key not in known:
                errors.append(_error("week", key, "unknown_pain_flag", key, sorted(known), f"{key!r} is not a slot or exercise on this plan."))
        plan_json["_pain_flags"] = sorted(set(pain))

    # The limits apply to the week as it would be saved: valid new entries over the ones kept.
    candidate = _copy(plan)
    candidate["_pain_flags"] = plan_json.get("_pain_flags", [])
    cand = {(d["day_of_week"], e["slot"]): e for d in lifting_days(candidate) for e in d["exercises"]}
    for key, rx in staged.items():
        cand[key]["_prescription"] = rx  # None where the entry itself failed: left out of the limit checks
    errors.extend(check_week(db, plan, candidate))
    if errors:
        raise PrescriptionError(errors)

    for key, rx in staged.items():
        # An unchanged prescription keeps its id (and its record); a changed one starts a new record.
        old = planned[key].get("_prescription") or {}
        same = old.get("id") and {k: v for k, v in old.items() if k != "id"} == rx
        planned[key]["_prescription"] = {**rx, "id": old["id"] if same else uuid.uuid4().hex}
    if trainer_notes is not None:
        plan.trainer_notes = trainer_notes.strip()
    rebuild(db, plan, plan_json)
    _set_stage(plan_json)
    _save(db, plan, plan_json)
    return plan


# ------------------------------------------------------------------ #
# Edits                                                                #
# ------------------------------------------------------------------ #

def swap_exercise(db: Session, plan: WeeklyPlan, day_of_week: str, slot: str, template_id: str) -> WeeklyPlan:
    """The swapped-in exercise has no prescription until finalize_week gives it one that passes."""
    _editable(plan)
    plan_json = _copy(plan)
    day = next((d for d in lifting_days(plan_json) if d["day_of_week"] == day_of_week.lower()), None)
    if not day:
        raise PlanningError(f"{day_of_week} is not a lifting day on this plan.")
    ex = next((e for e in day["exercises"] if e["slot"] == slot), None)
    if not ex:
        raise PlanningError(f"No {slot} exercise on {day_of_week}. Slots there: {[e['slot'] for e in day['exercises']]}")
    option = next((o for o in enabled_pool(db).get(slot, []) if o["template_id"] == template_id), None)
    if not option:
        raise PlanningError(f"{template_id!r} is not an enabled {slot} option — use list_slot_options.")
    if ex["exercise_template_id"] != template_id:
        ex.update(exercise_template_id=template_id, name=option["name"], _prescription=None)
    rebuild(db, plan, plan_json)
    _set_stage(plan_json)
    _save(db, plan, plan_json)
    return plan


def move_workout(db: Session, plan: WeeklyPlan, from_day: str, to_day: str) -> WeeklyPlan:
    """Swap the full contents (type + exercises) of two days. Prescriptions move with their exercises."""
    _editable(plan)
    plan_json = _copy(plan)
    days = {d["day_of_week"]: d for d in plan_json["days"]}
    a, b = days.get(from_day.lower()), days.get(to_day.lower())
    if not a or not b:
        raise PlanningError(f"Days must be one of {DAYS_OF_WEEK}.")
    if a["type"] == "rest" and b["type"] == "rest":
        raise PlanningError("Both days are rest days — nothing to move.")
    a["type"], b["type"] = b["type"], a["type"]
    a["exercises"], b["exercises"] = b["exercises"], a["exercises"]
    a["eased"], b["eased"] = bool(b.get("eased")), bool(a.get("eased"))
    rebuild(db, plan, plan_json)
    _save(db, plan, plan_json)
    return plan


# ------------------------------------------------------------------ #
# Approve / push                                                       #
# ------------------------------------------------------------------ #

def _check_before_push(db: Session, plan: WeeklyPlan, plan_json: dict) -> None:
    """History or limits may have changed since the card was drawn; the week must still pass."""
    goal = get_state(db).goal
    if plan_json["goal"] != goal:
        raise PlanningError(f"The goal changed to {goal} after this week was planned for {plan_json['goal']}. Plan the week again.")
    errors = check_week(db, plan, plan_json)
    if errors:
        raise PlanningError(
            "This week no longer passes its checks, so nothing was pushed. Ask Claude to fix it:\n"
            + "\n".join(f"- {e['day']} {e['slot']}: {e['message']}" for e in errors)
        )


def _validate_pushable(plan_json: dict) -> None:
    empty = [f"{d['day_of_week']} ({d['type']})" for d in lifting_days(plan_json) if not d.get("exercises")]
    if empty:
        raise PlanningError(f"Day(s) with no exercises: {', '.join(empty)} — Hevy rejects empty routines.")
    missing = [f"{d['day_of_week']} {e['slot']} ({e['name']})" for d in lifting_days(plan_json) for e in d["exercises"]
               if not prescription_of(e)]
    if missing:
        raise PlanningError(f"Needs a prescription first: {', '.join(missing)}.")
    if plan_json.get("_generation", {}).get("stage") not in (None, "ready"):
        raise PlanningError("Plan isn't finished — exercises and prescriptions must be submitted first.")


def _routine_id(result: dict) -> str | None:
    # POST /routines wraps the routine in a list; PUT returns it unwrapped.
    routine = result.get("routine")
    if isinstance(routine, list):
        return routine[0]["id"] if routine else None
    if isinstance(routine, dict):
        return routine.get("id")
    return None


def plan_revision(plan: WeeklyPlan) -> str:
    """Fingerprint of exactly what a card/page shows — approving from a stale card is refused."""
    import hashlib
    import json

    snapshot = {k: v for k, v in plan.plan_json.items() if k != "hevy_routine_ids"}
    raw = json.dumps([snapshot, plan.status, plan.trainer_notes], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def approve_and_push(db: Session, hevy: HevyClient, plan: WeeklyPlan, revision: str) -> WeeklyPlan:
    """Draft → push to Hevy and approve. Approved with unpushed edits → push the update.
    The only path in the app that writes to Hevy; reached solely from a user click on a
    rendering of the plan, whose revision must still match what's stored."""
    if revision != plan_revision(plan):
        raise PlanningError("This card is out of date — the plan changed after it was drawn. Approve from the newest card.")
    _editable(plan)
    plan_json = _copy(plan)
    _validate_pushable(plan_json)
    _check_before_push(db, plan, plan_json)

    if plan.status == "approved":
        if not plan_json.get("_unpushed_changes"):
            raise PlanningError("Already approved and in sync with Hevy.")
    # Hevy's API can't delete routines, so old ones are left for the user to remove by hand.
    # After a move_workout, a routine whose day became rest is reused for a lifting day
    # that has none, rather than creating another routine.
    existing = dict(plan_json.get("hevy_routine_ids", {}))
    lifting = [d["day_of_week"] for d in lifting_days(plan_json)]
    freed = [existing.pop(dow) for dow in list(existing) if dow not in lifting]
    for dow in lifting:
        if dow not in existing and freed:
            existing[dow] = freed.pop(0)

    results = hevy.push_plan(plan_json, routine_ids=existing)
    plan_json["hevy_routine_ids"] = {r["day"]: _routine_id(r["result"]) or existing.get(r["day"]) for r in results}
    plan_json.pop("_unpushed_changes", None)

    if plan.status == "draft":
        # One approved plan per week: a re-plan replaces the one before it. Its Hevy routines stay
        # until the user deletes them (the API can't).
        replaced = db.query(WeeklyPlan).filter(
            WeeklyPlan.status == "approved", WeeklyPlan.start_date == plan.start_date, WeeklyPlan.id != plan.id,
        ).all()
        for old in replaced:
            old.status = "superseded"
        if replaced:
            plan_json["_replaced_plans"] = [old.id for old in replaced]
        plan.status = "approved"
        plan.approved_at = datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC, as the column stores
        state = get_state(db)
        state.current_week += 1
        if state.is_cold_start and state.current_week > 2:
            state.is_cold_start = False

    plan.plan_json = plan_json
    flag_modified(plan, "plan_json")
    db.commit()
    db.refresh(plan)
    return plan


# ------------------------------------------------------------------ #
# Easing a single day                                                  #
# ------------------------------------------------------------------ #

def current_plan(db: Session, on: date) -> WeeklyPlan | None:
    """The approved plan covering a date; the latest one if a week was re-planned."""
    return (
        db.query(WeeklyPlan)
        .filter(WeeklyPlan.status == "approved", WeeklyPlan.start_date <= on, WeeklyPlan.start_date > on - timedelta(days=7))
        .order_by(desc(WeeklyPlan.start_date), desc(WeeklyPlan.week_number))
        .first()
    )


def day_options(plan: WeeklyPlan, day_of_week: str) -> dict:
    """A day's planned and lighter prescriptions side by side."""
    day = next((d for d in plan.plan_json["days"] if d["day_of_week"] == day_of_week), None)
    if not day:
        raise PlanningError(f"Day must be one of {DAYS_OF_WEEK}.")
    exercises = []
    for ex in day.get("exercises", []):
        full = ex.get("_full_sets") or ex["sets"]
        if not full:
            continue
        exercises.append({
            "name": ex["name"], "reps": full[0]["reps"], "load_lbs": full[0]["load_lbs"],
            "planned_sets": len(full), "lighter_sets": len(lighter_sets(full)),
        })
    return {
        "day_of_week": day_of_week,
        "date": date_of(plan.start_date, day_of_week),
        "type": day["type"],
        "eased": bool(day.get("eased")),
        "exercises": exercises,
    }


def set_day_eased(
    db: Session, hevy: HevyClient, plan: WeeklyPlan, day_of_week: str, eased: bool, revision: str,
) -> WeeklyPlan:
    """Switch one day of an approved week to its lighter version (or back) and update only that
    day's Hevy routine. Writes to Hevy, so it's reached solely from a user click on the Today page."""
    if revision != plan_revision(plan):
        raise PlanningError("This is out of date because the plan changed. Open today's workout again.")
    if plan.status != "approved":
        raise PlanningError("This week isn't approved yet.")
    if plan.plan_json.get("_unpushed_changes"):
        raise PlanningError("This week has edits that aren't in Hevy yet. Push those first.")
    plan_json = _copy(plan)
    day = next((d for d in lifting_days(plan_json) if d["day_of_week"] == day_of_week), None)
    if not day:
        raise PlanningError(f"{day_of_week} is not a lifting day on this plan.")
    if bool(day.get("eased")) == eased:
        return plan

    _restore_full(day)
    day["eased"] = eased
    _apply_easing(day)

    ids = plan_json.setdefault("hevy_routine_ids", {})
    try:
        result = hevy.push_day(day, plan_json, ids.get(day_of_week))
    except (ValueError, httpx.HTTPError) as e:
        raise PlanningError(f"Hevy didn't accept the update, so nothing changed here. ({e})") from e
    ids[day_of_week] = _routine_id(result) or ids.get(day_of_week)
    plan.plan_json = plan_json
    flag_modified(plan, "plan_json")
    db.commit()
    db.refresh(plan)
    return plan


# ------------------------------------------------------------------ #
# View model (for the in-chat card UI and text summaries)              #
# ------------------------------------------------------------------ #

def _rx(ex: dict) -> dict:
    sets = ex.get("sets") or []
    return {"sets": len(sets), "reps": sets[0]["reps"] if sets else None, "load_lbs": sets[0]["load_lbs"] if sets else None}


def _change(rx: dict | None, last: dict | None, name: str) -> str:
    """Direction vs the same exercise last week: weight first, then reps, then sets."""
    if not rx:
        return "needs_prescription"
    if not last:  # last week's entry is looked up by exercise, so none means it's new
        return "new"
    for now, before in ((rx["load_lbs"], last["load_lbs"] or 0), (rx["reps"], last["reps"] or 0), (rx["sets"], last["sets"])):
        if now != before:
            return "up" if now > before else "down"
    return "same"


def plan_view(db: Session, plan: WeeklyPlan) -> dict:
    # Compared with the same exercise last week: on the same day if it was done then (Monday's deadlift
    # against last Monday's, not Thursday's RDL in the same slot), otherwise on any day.
    prev = previous_approved(db, plan)
    prev_same_day: dict[tuple[str, str], dict] = {}
    prev_any_day: dict[str, dict] = {}
    if prev:
        for d in prev.plan_json.get("days", []):
            for ex in d.get("exercises", []):
                last = {"name": ex["name"], **_rx({"sets": ex.get("_full_sets") or ex.get("sets")})}
                prev_same_day.setdefault((d["day_of_week"], ex["exercise_template_id"]), last)
                prev_any_day.setdefault(ex["exercise_template_id"], last)

    start = date.fromisoformat(plan.plan_json["start_date"])
    recent = trained_recently(db, plan)
    pain = pain_flags(db, plan, plan.plan_json)
    days = []
    for d in sorted(plan.plan_json["days"], key=lambda d: date_of(start, d["day_of_week"])):
        day_date = date_of(start, d["day_of_week"])
        exercises = []
        for ex in d.get("exercises", []):
            rx, engine = prescription_of(ex), ex.get("_engine")
            differs = engine and rx and (engine["sets"], engine["reps"], engine["load_lbs"]) != (rx["sets"], rx["reps"], rx["load_lbs"])
            tid = ex["exercise_template_id"]
            last = prev_same_day.get((d["day_of_week"], tid)) or prev_any_day.get(tid)
            exercises.append({
                "name": ex["name"],
                "slot": ex["slot"],
                "superset_id": ex.get("superset_id"),
                **_rx(ex),
                "target_rpe": rx["target_rpe"] if rx else None,
                "action": _change(rx, last, ex["name"]),
                "reason": rx["reason"] if rx else None,
                "engine": {k: engine[k] for k in ("sets", "reps", "load_lbs")} if differs else None,
                "no_history": ex["exercise_template_id"] not in recent,
                "pain": pain.get(ex["exercise_template_id"]) or pain.get(ex["slot"]),
                "last_week": last,
            })
        days.append({
            "day_of_week": d["day_of_week"], "date": f"{day_date:%b} {day_date.day}",
            "type": d["type"], "eased": bool(d.get("eased")), "exercises": exercises,
        })

    gen = plan.plan_json.get("_generation") or {}
    return {
        "plan_id": plan.id,
        "revision": plan_revision(plan),
        "week_number": plan.week_number,
        "start_date": plan.plan_json["start_date"],
        "goal": plan.goal,
        "status": plan.status,
        "stage": gen.get("stage", "ready"),
        "profile": gen.get("profile"),
        "unpushed_changes": bool(plan.plan_json.get("_unpushed_changes")),
        "trainer_notes": plan.trainer_notes,
        "has_last_week": prev is not None,
        "days": days,
    }


def plan_text(view: dict) -> str:
    """Compact text rendering for the model (it doesn't see the card UI's structuredContent)."""
    lines = [
        f"Plan {view['plan_id']} — week {view['week_number']} starting {view['start_date']}, goal {view['goal']}, "
        f"status {view['status']}{' (edited since push — needs Push to Hevy)' if view['unpushed_changes'] else ''}"
    ]
    for d in view["days"]:
        if d["type"] == "rest":
            lines.append(f"{d['day_of_week'].capitalize()} {d['date']}: rest")
            continue
        lines.append(f"{d['day_of_week'].capitalize()} {d['date']} ({d['type']}{', lighter version' if d['eased'] else ''}):")
        for e in d["exercises"]:
            if e["action"] == "needs_prescription":
                lines.append(f"  - [{e['slot']}] {e['name']}: NEEDS A PRESCRIPTION")
                continue
            engine = f" (engine: {e['engine']['sets']}x{e['engine']['reps']} @ {e['engine']['load_lbs']})" if e["engine"] else ""
            flag = (" [no history]" if e["no_history"] else "") + (" [pain flagged]" if e["pain"] else "")
            lines.append(f"  - [{e['slot']}] {e['name']}: {e['sets']}x{e['reps']} @ {e['load_lbs']} lbs, RPE {e['target_rpe']:g}"
                         f"{engine}{flag} — {e['reason']}")
    return "\n".join(lines)
