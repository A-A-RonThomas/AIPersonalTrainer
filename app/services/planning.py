"""
Deterministic plan building, shared by the MCP tools and the web routes.

A draft plan is built in steps, each driven by one MCP tool call:
  1. prepare_week  -> sync Hevy, create a draft holding only the day skeleton
  2. set_picks     -> Claude's exercise choice per (day, slot), validated against the enabled pool
  3. set_coaching  -> Claude's bounded review choices, cold-start loads, trainer notes

Claude's inputs are stored verbatim in plan_json under underscore keys (_picks are
the exercises themselves; _review, _cold_start_loads) and every set prescription is
re-derived from them by rebuild() — so nothing Claude sends is ever written into a
set directly. Each input is checked against a menu the engine built:
  - picks must be an enabled template_id classified into that slot
  - review choices must be "accept" or a key of that exercise's pre-computed alternatives
  - cold-start loads are only accepted for exercises the engine left unpriced
"""

import re
from collections import defaultdict
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import desc
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.engine.e1rm import current_e1rm, session_e1rm, working_sets
from app.engine.evaluation import Prescriptions, build_eval_map, planned_reps
from app.engine.progression import ProgressionDecision, get_scheme, round5
from app.engine.skeleton import ANCHOR_SLOTS, DAY_TYPE_SLOTS, SUPERSET_PAIRS
from app.engine.split import DAYS_OF_WEEK, date_of, labeled_split, week_start
from app.hevy.adapter import LIGHT_MARK, HevyClient
from app.models import ExerciseHistory, ExerciseProfile, ExerciseTemplate, ProgramState, WeeklyPlan

PROGRESSION_ACTIONS = {"progress_reps", "add_set", "progress_load"}
HISTORY_WEEKS = 4
EVIDENCE_WEEKS = 8  # how far back prepare_week's per-exercise evidence reaches
SYNC_WEEKS = EVIDENCE_WEEKS + 1
NOTE_CHARS = 200
ROUTINE_TITLE_WEEK = re.compile(r"^W(\d+) ")  # "W18 Lower — Dec 8", as titled by the Hevy adapter
TITLE_MATCH_DAYS = 14  # how far from its plan's start a workout's title week is still believed
COLD_START_LOAD_MAX = 1000  # sanity cap on a Claude-inferred starting load


class PlanningError(ValueError):
    """A request the engine refuses — returned to Claude as a tool error so it can correct itself."""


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
    return db.query(WeeklyPlan).filter(
        WeeklyPlan.week_number == plan.week_number - 1,
        WeeklyPlan.status == "approved",
    ).first()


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
    for p in db.query(WeeklyPlan).filter(WeeklyPlan.status == "approved"):
        for d in p.plan_json.get("days", []):
            for ex in d.get("exercises", []):
                if ex.get("sets") and ex["sets"][0].get("reps"):
                    first = ex["sets"][0]
                    rx.setdefault((p.week_number, ex["exercise_template_id"]), (first["reps"], first.get("load_lbs") or 0, p.goal))
    return rx


def planned_by_week(db: Session) -> dict[tuple[int, str], str]:
    """{(week_number, template_id): "3x7 @ 185"} from approved plans."""
    planned: dict[tuple[int, str], str] = {}
    for p in db.query(WeeklyPlan).filter(WeeklyPlan.status == "approved").order_by(WeeklyPlan.id):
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

    plans = db.query(WeeklyPlan).filter(WeeklyPlan.status == "approved").order_by(
        WeeklyPlan.start_date, WeeklyPlan.week_number,
    ).all()
    starts = {p.week_number: p.start_date for p in plans}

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
    db.commit()
    return synced


# ------------------------------------------------------------------ #
# Step 1: prepare                                                      #
# ------------------------------------------------------------------ #

def previous_picks(db: Session) -> dict[str, str]:
    """Last approved week's exercise name per slot."""
    last = db.query(WeeklyPlan).filter(WeeklyPlan.status == "approved").order_by(desc(WeeklyPlan.week_number)).first()
    if not last:
        return {}
    return {ex["slot"]: ex["name"] for day in last.plan_json.get("days", []) for ex in day.get("exercises", [])}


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
                    "options": pool.get(s.key, []),
                }
                for s in DAY_TYPE_SLOTS[day["type"]]
            ],
        })
    return {"days": days, "last_week_picks": previous_picks(db)}


def rep_ranges(goal: str) -> dict:
    scheme = get_scheme(goal)
    return {"goal": goal, "reps": [scheme.rep_min, scheme.rep_max], "max_sets": scheme.max_sets}


def exercise_evidence(db: Session, plan: WeeklyPlan) -> dict[str, dict]:
    """{template_id: evidence} for every enabled option on this plan's lifting days that was trained in
    the last EVIDENCE_WEEKS: sessions newest first (planned vs done, RPE, session e1RM), current e1RM
    with confidence and trend, the user's notes, and the engine's suggestion, which is a reference only.
    Options missing from it have no history in that window."""
    pool = enabled_pool(db)
    slots = {s.key for day in lifting_days(plan.plan_json) for s in DAY_TYPE_SLOTS[day["type"]]}
    names = {o["template_id"]: o["name"] for slot in slots for o in pool.get(slot, [])}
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
    engine, _, _, _ = build_eval_map(history_for(db, plan.week_number), plan.goal, prescriptions_for(db))

    out: dict[str, dict] = {}
    for tid, history in rows.items():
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
        if current:
            entry["e1rm"] = {
                "current": current.value, "confidence": "low" if current.low_confidence else "normal",
                "trend": current.trend, "sessions_used": current.sessions_used,
            }
        else:
            entry["e1rm"] = {"current": None, "why": "bodyweight" if equipment.get(tid) == "none" else "no load logged"}
        if (d := engine.get(tid)) is not None:
            entry["engine_suggestion"] = {
                "reference_only": True, "sets": d.new_sets, "reps": d.new_reps, "load_lbs": d.new_load_lbs,
                "action": d.action, "reason": d.reason,
            }
        out[tid] = entry
    return out


# ------------------------------------------------------------------ #
# Rebuild: derive every set from stored inputs                         #
# ------------------------------------------------------------------ #

def _cold_start_sets(slot: str, goal: str) -> list[dict]:
    """Bottom of the active scheme's rep band, load 0 (unpriced)."""
    is_compound = slot.endswith("_compound") or slot in ("hip_hinge", "vertical_pull", "horizontal_pull")
    n = 3 if (goal == "hypertrophy" or is_compound) else 2
    rep_min = get_scheme(goal).rep_min
    return [{"set_number": i + 1, "reps": rep_min, "load_lbs": 0, "rpe_target": 8} for i in range(n)]


class EvalContext:
    """The engine's decisions for this plan's week, with Claude's review overrides applied."""

    def __init__(self, db: Session, plan_json: dict):
        self.history = history_for(db, plan_json["week_number"])
        self.equipment = {t.template_id: t.equipment for t in db.query(ExerciseTemplate)}
        # The slot-level decision comes from the slot's most recent session (see evaluation._latest).
        self.slot_source: dict[str, str] = {}
        for h in sorted(self.history, key=lambda h: (h.week_number, h.workout_date)):
            self.slot_source[h.slot] = h.exercise_template_id
        self.goal = plan_json["goal"]
        self.prescriptions = prescriptions_for(db)
        self.id_map, self.slot_map, self.id_alts, self.slot_alts = build_eval_map(
            self.history, self.goal, self.prescriptions,
        )
        for key, choice in (plan_json.get("_review") or {}).items():
            alts = self.id_alts.get(key) or self.slot_alts.get(key) or {}
            picked = alts.get(choice)
            if picked is None:
                continue
            # The alternatives' reasons already start with "coach review ...".
            overridden = ProgressionDecision(
                picked.action, picked.new_load_lbs, picked.new_reps, picked.new_sets, picked.reason,
            )
            if key in self.id_alts:
                self.id_map[key] = overridden
            else:
                self.slot_map[key] = overridden

    def borrows_from_slot(self, tid: str, slot: str) -> bool:
        """An exercise with no history of its own takes the weight of the slot's last exercise only
        when both use the same equipment. Cable crunch weight on a hanging knee raise, or cable
        fly weight on dumbbells, is wrong; those start fresh instead (cold start)."""
        source = self.slot_source.get(slot)
        mine = self.equipment.get(tid)
        return bool(source and mine and mine != "none" and self.equipment.get(source) == mine)

    def review_key(self, tid: str, slot: str) -> str | None:
        """Key under which this exercise's progression can be reviewed, mirroring decision() precedence."""
        if self.id_map.get(tid) is not None:
            return tid if tid in self.id_alts else None
        if not self.borrows_from_slot(tid, slot):
            return None
        return slot if slot in self.slot_alts else None

    def decision(self, tid: str, slot: str) -> ProgressionDecision | None:
        if self.id_map.get(tid) is not None:
            return self.id_map[tid]
        return self.slot_map.get(slot) if self.borrows_from_slot(tid, slot) else None


def _assign_supersets(day: dict) -> None:
    pairs = SUPERSET_PAIRS.get(day["type"], [])
    slot_to_ss = {s: i for i, pair in enumerate(pairs, start=1) for s in pair}
    for ex in day["exercises"]:
        ex["superset_id"] = slot_to_ss.get(ex["slot"])
    grouped: dict[int, list] = defaultdict(list)
    solo = []
    for ex in day["exercises"]:
        (grouped[ex["superset_id"]] if ex["superset_id"] is not None else solo).append(ex)
    day["exercises"] = [ex for sid in sorted(grouped) for ex in grouped[sid]] + solo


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


def rebuild(db: Session, plan_json: dict) -> EvalContext:
    """Recompute every set prescription from the engine + stored Claude inputs. Mutates plan_json."""
    ctx = EvalContext(db, plan_json)
    loads = plan_json.get("_cold_start_loads") or {}
    for day in plan_json["days"]:
        if day["type"] not in DAY_TYPE_SLOTS:
            day["exercises"] = []
            continue
        for ex in day["exercises"]:
            tid, slot = ex["exercise_template_id"], ex["slot"]
            d = ctx.decision(tid, slot)
            ex.pop("_progression", None)
            ex.pop("_cold_start", None)
            if d and d.new_load_lbs > 0:
                ex["sets"] = [
                    {"set_number": i + 1, "reps": d.new_reps, "load_lbs": d.new_load_lbs, "rpe_target": 8}
                    for i in range(d.new_sets)
                ]
                ex["_progression"] = {"action": d.action, "reason": d.reason}
            else:
                ex["sets"] = _cold_start_sets(slot, plan_json["goal"])
                ex["_cold_start"] = True
                if tid in loads:
                    for s in ex["sets"]:
                        s["load_lbs"] = loads[tid]
        _apply_easing(day)
        _assign_supersets(day)
    return ctx


def _save(db: Session, plan: WeeklyPlan, plan_json: dict) -> None:
    if plan.status == "approved":
        plan_json["_unpushed_changes"] = True
    plan.plan_json = plan_json
    flag_modified(plan, "plan_json")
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

    errors = []
    for day in lifting_days(plan_json):
        dow = day["day_of_week"]
        day_picks = {k: v for k, v in (picks.get(dow) or {}).items()}
        exercises = []
        for s in DAY_TYPE_SLOTS[day["type"]]:
            tid = day_picks.pop(s.key, None)
            if not tid:
                if pool.get(s.key):
                    errors.append(f"{dow}: missing pick for slot {s.key}")
                continue
            hit = by_id.get(tid)
            if not hit or hit[0] != s.key:
                errors.append(f"{dow}/{s.key}: {tid!r} is not an enabled option for that slot")
                continue
            exercises.append({"slot": s.key, "exercise_template_id": tid, "name": hit[1], "sets": []})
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

    plan_json["_review"] = {}
    plan_json["_cold_start_loads"] = {}
    plan_json["_generation"]["stage"] = "coaching"
    rebuild(db, plan_json)
    _save(db, plan, plan_json)
    return plan


def coaching_menu(db: Session, plan: WeeklyPlan) -> dict:
    """Review candidates (engine progressions + pre-computed alternatives + rolling history)
    and unpriced cold-start exercises (with same-day priced loads for ratio inference)."""
    ctx = EvalContext(db, plan.plan_json)
    engine_id_map, engine_slot_map, _, _ = build_eval_map(ctx.history, ctx.goal, ctx.prescriptions)
    by_id: dict[str, list] = defaultdict(list)
    by_slot: dict[str, list] = defaultdict(list)
    for h in ctx.history:
        by_id[h.exercise_template_id].append(h)
        by_slot[h.slot].append(h)

    def _sessions(rows: list) -> list[dict]:
        return [
            {"week": r.week_number, "date": r.workout_date.isoformat(), "exercise": r.exercise_name, "sets": r.sets_data}
            for r in sorted(rows, key=lambda r: (r.week_number, r.workout_date))
        ]
    # Rolling history shows the target each session was scored against, so review can see misses.
    def _with_targets(rows: list) -> list[dict]:
        out = _sessions(rows)
        for item, r in zip(out, sorted(rows, key=lambda r: (r.week_number, r.workout_date))):
            item["target_reps"] = planned_reps(r, ctx.prescriptions)
        return out

    reviewed = plan.plan_json.get("_review") or {}
    review, cold = {}, []
    for day in lifting_days(plan.plan_json):
        priced = [
            {"name": e["name"], "slot": e["slot"], "load_lbs": e["sets"][0]["load_lbs"]}
            for e in day["exercises"] if not e.get("_cold_start")
        ]
        for ex in day["exercises"]:
            tid, slot = ex["exercise_template_id"], ex["slot"]
            key = ctx.review_key(tid, slot)
            if key and key not in review:
                alts = ctx.id_alts.get(key) or ctx.slot_alts.get(key)
                # Show the engine's own proposal, not an already-applied override.
                proposal = (engine_id_map if key == tid else engine_slot_map)[key]
                review[key] = {
                    "exercise": ex["name"],
                    "engine_proposes": {"action": proposal.action, "reason": proposal.reason},
                    "alternatives": {k: {"action": v.action, "reason": v.reason} for k, v in alts.items()},
                    "current_choice": reviewed.get(key, "accept"),
                    "rolling_history": _with_targets(by_id[key] if key == tid else by_slot[key]),
                }
            if ex.get("_cold_start"):
                cold.append({
                    "exercise_template_id": tid,
                    "name": ex["name"],
                    "slot": slot,
                    "day_of_week": day["day_of_week"],
                    "same_day_priced_loads": priced,
                    "slot_history": _sessions(by_slot[slot])[-4:],
                    "current_load_lbs": (plan.plan_json.get("_cold_start_loads") or {}).get(tid),
                })
    return {"review": review, "cold_start": cold}


# ------------------------------------------------------------------ #
# Step 3: coaching                                                     #
# ------------------------------------------------------------------ #

def set_coaching(
    db: Session,
    plan: WeeklyPlan,
    review: dict[str, str] | None,
    cold_start_loads: dict[str, int] | None,
    trainer_notes: str | None,
) -> WeeklyPlan:
    """Merge Claude's review choices / cold-start loads / notes into the plan. Callable repeatedly."""
    plan_json = _copy(plan)
    if plan_json.get("_generation", {}).get("stage") == "select":
        raise PlanningError("Pick exercises first (choose_exercises).")
    ctx = rebuild(db, plan_json)
    errors = []

    stored_review = dict(plan_json.get("_review") or {})
    allowed_review = {}
    cold_ids = set()
    for day in lifting_days(plan_json):
        for ex in day["exercises"]:
            key = ctx.review_key(ex["exercise_template_id"], ex["slot"])
            if key:
                allowed_review[key] = set((ctx.id_alts.get(key) or ctx.slot_alts.get(key)).keys())
            if ex.get("_cold_start"):
                cold_ids.add(ex["exercise_template_id"])

    for key, choice in (review or {}).items():
        if key not in allowed_review:
            errors.append(f"review {key!r}: not under review (the engine already deloaded/transitioned it, or it's not on the plan)")
        elif choice == "accept":
            stored_review.pop(key, None)
        elif choice in allowed_review[key]:
            stored_review[key] = choice
        else:
            errors.append(f"review {key!r}: {choice!r} must be 'accept' or one of {sorted(allowed_review[key])}")

    stored_loads = dict(plan_json.get("_cold_start_loads") or {})
    for tid, load in (cold_start_loads or {}).items():
        if tid not in cold_ids:
            errors.append(f"load {tid!r}: the engine already priced this exercise from history (or it's not on the plan) — loads are only accepted for cold-start exercises")
            continue
        try:
            value = round5(float(load))
        except (TypeError, ValueError):
            errors.append(f"load {tid!r}: {load!r} is not a number")
            continue
        if not 0 <= value <= COLD_START_LOAD_MAX:
            errors.append(f"load {tid!r}: {value} lbs is outside 0–{COLD_START_LOAD_MAX}")
            continue
        stored_loads[tid] = value

    if errors:
        raise PlanningError("Rejected, nothing saved:\n- " + "\n- ".join(errors))

    plan_json["_review"] = stored_review
    plan_json["_cold_start_loads"] = stored_loads
    if trainer_notes is not None:
        plan.trainer_notes = trainer_notes.strip()
    plan_json.setdefault("_generation", {})["stage"] = "ready"
    rebuild(db, plan_json)
    _save(db, plan, plan_json)
    return plan


# ------------------------------------------------------------------ #
# Edits                                                                #
# ------------------------------------------------------------------ #

def swap_exercise(db: Session, plan: WeeklyPlan, day_of_week: str, slot: str, template_id: str) -> WeeklyPlan:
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
    ex.update(exercise_template_id=template_id, name=option["name"])
    rebuild(db, plan_json)
    _save(db, plan, plan_json)
    return plan


def move_workout(db: Session, plan: WeeklyPlan, from_day: str, to_day: str) -> WeeklyPlan:
    """Swap the full contents (type + exercises) of two days."""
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
    rebuild(db, plan_json)
    _save(db, plan, plan_json)
    return plan


# ------------------------------------------------------------------ #
# Approve / push                                                       #
# ------------------------------------------------------------------ #

def _validate_pushable(plan_json: dict) -> None:
    empty = [f"{d['day_of_week']} ({d['type']})" for d in lifting_days(plan_json) if not d.get("exercises")]
    if empty:
        raise PlanningError(f"Day(s) with no exercises: {', '.join(empty)} — Hevy rejects empty routines.")
    if plan_json.get("_generation", {}).get("stage") not in (None, "ready"):
        raise PlanningError("Plan isn't finished — exercises and coaching review must be submitted first.")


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
    plan_json = _copy(plan)
    _validate_pushable(plan_json)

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
        plan.status = "approved"
        plan.approved_at = datetime.utcnow()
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


def plan_view(db: Session, plan: WeeklyPlan) -> dict:
    prev = previous_approved(db, plan)
    prev_by_slot: dict[str, dict] = {}
    if prev:
        for d in prev.plan_json.get("days", []):
            for ex in d.get("exercises", []):
                prev_by_slot.setdefault(ex["slot"], {
                    "name": ex["name"], **_rx({"sets": ex.get("_full_sets") or ex.get("sets")}),
                })

    start = date.fromisoformat(plan.plan_json["start_date"])
    days = []
    for d in sorted(plan.plan_json["days"], key=lambda d: date_of(start, d["day_of_week"])):
        day_date = date_of(start, d["day_of_week"])
        exercises = []
        for ex in d.get("exercises", []):
            p = ex.get("_progression") or {}
            exercises.append({
                "name": ex["name"],
                "slot": ex["slot"],
                "superset_id": ex.get("superset_id"),
                **_rx(ex),
                "action": "cold_start" if ex.get("_cold_start") else p.get("action"),
                "reason": "no history — starting load inferred" if ex.get("_cold_start") else p.get("reason"),
                "last_week": prev_by_slot.get(ex["slot"]),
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
            load = f"{e['load_lbs']} lbs" if e["load_lbs"] else "load TBD"
            lines.append(f"  - [{e['slot']}] {e['name']}: {e['sets']}x{e['reps']} @ {load} — {e['action'] or ''}")
    return "\n".join(lines)
