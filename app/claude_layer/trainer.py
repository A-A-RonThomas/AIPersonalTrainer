"""
Claude layer — qualitative decisions only.
- Exercise selection & rotation within slots
- Reading freeform notes
- Bounded review of proposed progressions against rolling history
- Trainer-voice explanation of changes
- Chat-based plan edits
"""

import json

import anthropic

from app.config import settings
from app.engine.progression import ProgressionDecision
from app.engine.skeleton import ANCHOR_SLOTS

client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
MODEL = "claude-sonnet-4-6"

GOAL_BLURBS = {
    "endurance": (
        "whose goal is endurance: hold current strength/muscle roughly steady and build running "
        "capacity. Under this program, load NEVER increases; it only holds or is cut by the "
        "deterministic engine. Progress happens via climbing reps within a band, then adding a set."
    ),
    "strength": (
        "whose goal is strength: build maximal strength via low-rep, heavier work while keeping "
        "running capacity going. Under this program, sets are fixed and load DOES climb once reps "
        "hit the top of a low band (the deterministic engine handles this) — reps then reset to the "
        "bottom of the band. Load only ever moves down on a deload."
    ),
    "hypertrophy": (
        "whose goal is hypertrophy: build muscle via moderate-rep progressive overload — 3 fixed "
        "sets per exercise, 6-12 reps. Under this program, load DOES climb once reps hit the top of "
        "the band (the deterministic engine handles this) — reps then reset to the bottom of the "
        "band. Load only ever moves down on a deload."
    ),
}


def _system_prompt(goal: str) -> str:
    blurb = GOAL_BLURBS.get(goal, GOAL_BLURBS["endurance"])
    return f"""You are an experienced coach programming a week of training for a single user
{blurb}
Your job is the qualitative layer: exercise selection, rotation, reading notes, and explaining changes.
All progression math has already been computed deterministically — do not change loads, reps, or
set counts unless explicitly asked; that also means never touching sets/reps/load to "fix" them
toward the other scheme.

The week is laid out on one of two split styles with supersets, chosen by the user in setup:
- Upper/Lower days cover — Upper: chest compound, vertical pull, shoulder compound, horizontal pull, tricep isolation, bicep, rear delt. Lower: quad compound, hip hinge, glute, calf, core.
- Push/Pull/Legs days cover — Push: chest compound, shoulder compound, chest isolation, shoulder isolation, tricep isolation. Pull: vertical pull, horizontal pull, bicep, rear delt. Legs: quad compound, hip hinge, glute, calf, core.
- Exercises are supersetted by slot pair (e.g. chest compound ↔ vertical pull, shoulder compound ↔ horizontal pull, tricep ↔ bicep on upper; quad ↔ hip hinge, glute ↔ calf on lower/legs). Pairing is determined by slot — just select the best exercise per slot.

Rules:
- Keep the day's slot structure. Never drop a slot.
- Anchor compounds (marked anchor=true) stay fixed unless a pain note says otherwise.
- For non-anchor slots, pick a different exercise than last week when possible (variety without randomness).
- A pain note ("shoulder twinged", "knee ache") → swap that exercise for something joint-friendly, flag it clearly.
- A boredom note ("bored of X") → rotate to any other option in the slot.
- Respond in JSON only when asked for a plan object. Use plain text for trainer explanations.
- Keep explanations concise and direct — trainer voice, not coach-speak.
"""


def select_exercises(
    plan_shell: dict,
    slot_exercises: dict[str, list[dict]],  # {slot_key: [{name, template_id}]}
    previous_exercises: dict[str, str],  # {slot_key: exercise_name used last week}
    notes: str = "",
) -> dict:
    """
    Given a plan shell and available exercises per slot (from DB),
    ask Claude to fill in the exercise selection with real template IDs.
    """
    # Build per-day slot guide using only slots relevant to that day type
    from app.engine.skeleton import DAY_TYPE_SLOTS

    # Claude only ever sees/fills lifting days — rest days are handled
    # deterministically and are structurally excluded here so a bad parse
    # can never touch them.
    workout_days = [d for d in plan_shell["days"] if d["type"] in DAY_TYPE_SLOTS]

    day_slot_guide: dict[str, dict] = {}
    for day_type, slots in DAY_TYPE_SLOTS.items():
        guide = {}
        for slot in slots:
            options = slot_exercises.get(slot.key, [])
            anchor = " (anchor — keep fixed unless pain note)" if slot.key in ANCHOR_SLOTS else ""
            guide[slot.key + anchor] = [
                {"name": o["name"], "template_id": o["template_id"]}
                for o in options
            ]
        day_slot_guide[day_type] = guide

    prompt = f"""Fill in exercise selection for this week's plan.

Plan days:
{json.dumps([{"day_of_week": d["day_of_week"], "type": d["type"]} for d in workout_days], indent=2)}

Available exercises per slot (use ONLY these — pick the exact name and template_id):
{json.dumps(day_slot_guide, indent=2)}

Last week's exercise choices (rotate away from these for non-anchor slots):
{json.dumps(previous_exercises, indent=2)}

User notes for this week:
{notes or "None"}

Return the complete plan JSON with exercises filled in. Each exercise must use this structure:
{{"slot": "slot_key", "exercise_template_id": "<real template_id from above>", "name": "<exact name from above>", "sets": []}}

If a slot has no available exercises, omit it.
The sets arrays will be filled in by the progression engine — leave them empty.
Respond with ONLY the updated plan JSON, no other text."""

    msg = client.messages.create(
        model=MODEL,
        max_tokens=2000,
        system=_system_prompt(plan_shell.get("goal", "endurance")),
        messages=[{"role": "user", "content": prompt}],
    )

    raw = msg.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    result = json.loads(raw.strip())

    if isinstance(result, list):
        days = result
    else:
        days = result.get("days", result)

    # Merge Claude's lifting-day exercises back by day_of_week — rest days
    # keep whatever they already had (untouched).
    updated_by_dow = {d["day_of_week"]: d for d in days}
    for day in plan_shell["days"]:
        if day["day_of_week"] in updated_by_dow:
            day["exercises"] = updated_by_dow[day["day_of_week"]].get("exercises", [])
    return plan_shell


def review_progression(
    plan: dict,
    id_map: dict[str, ProgressionDecision],
    slot_map: dict[str, ProgressionDecision],
    id_alt_map: dict[str, dict[str, ProgressionDecision]],
    slot_alt_map: dict[str, dict[str, ProgressionDecision]],
    history: list,
    notes: str = "",
) -> tuple[dict[str, ProgressionDecision], dict[str, ProgressionDecision]]:
    """
    Bounded advisory review. The deterministic engine has already decided which
    exercises get to progress (more reps, an added set, or more load) this week.
    For those exercises only, Claude sees the full rolling history and notes and
    may pull the decision back to a pre-computed, more conservative alternative
    (hold or deload) — it picks from a fixed menu and can never invent its own
    numbers, upgrade a hold/deload into a progression, or touch anything the
    engine didn't already flag as progressing. Default is to accept the engine's
    proposal; a downgrade should be rare and justified by the data.
    """
    from collections import defaultdict

    from app.engine.skeleton import DAY_TYPE_SLOTS

    workout_days = [d for d in plan["days"] if d["type"] in DAY_TYPE_SLOTS]

    # (kind, key) -> display name, deduped, mirroring the same id-then-slot
    # precedence _fill_sets uses so review targets match what actually gets applied.
    candidates: dict[tuple[str, str], str] = {}
    for day in workout_days:
        for ex in day.get("exercises", []):
            tid = ex.get("exercise_template_id", "")
            slot = ex.get("slot", "")
            if id_map.get(tid) is not None:
                if tid in id_alt_map:
                    candidates[("id", tid)] = ex.get("name", slot)
            elif slot in slot_alt_map:
                candidates[("slot", slot)] = ex.get("name", slot)

    if not candidates:
        return id_map, slot_map

    by_id: dict[str, list] = defaultdict(list)
    by_slot: dict[str, list] = defaultdict(list)
    for h in history:
        by_id[h.exercise_template_id].append(h)
        by_slot[h.slot].append(h)

    def _sessions(rows: list) -> list[dict]:
        return [
            {"week": r.week_number, "sets": r.sets_data}
            for r in sorted(rows, key=lambda r: r.week_number)
        ]

    payload = {}
    for (kind, key), name in candidates.items():
        default = id_map[key] if kind == "id" else slot_map[key]
        alts = id_alt_map[key] if kind == "id" else slot_alt_map[key]
        rows = by_id[key] if kind == "id" else by_slot[key]
        payload[key] = {
            "name": name,
            "engine_proposes": {"action": default.action, "reason": default.reason},
            "alternatives": {k: {"action": v.action, "reason": v.reason} for k, v in alts.items()},
            "rolling_history": _sessions(rows),
        }

    prompt = f"""Review this week's proposed progressions — exercises the deterministic engine
wants to advance (more reps, an added set, or more load).

For each exercise below, decide "accept" (go with what the engine proposes) or the exact key of
one of its listed alternatives (a pre-computed, more conservative hold or deload). Pick a downgrade
ONLY when the rolling history or notes genuinely justify holding back — e.g. completions have
technically hit the rep target but sets look increasingly grinding week over week, a note flags
pain or heavy fatigue, or performance has been erratic rather than steadily improving. Default to
"accept" — most weeks should just accept the engine's proposal as-is.

You may ONLY respond with "accept" or one of the exact alternative keys given per exercise — never
invent a different action, reps, sets, or load number, and never pick an alternative more aggressive
than what the engine proposed.

Exercises to review (rolling_history is oldest-to-newest, most recent week last):
{json.dumps(payload, indent=2, default=str)}

User notes: {notes or "None"}

Respond with ONLY a JSON object mapping each exercise key above to your choice, e.g.:
{{"<key>": "accept", "<key2>": "hold"}}
No other text."""

    msg = client.messages.create(
        model=MODEL,
        max_tokens=1000,
        system=_system_prompt(plan.get("goal", "endurance")),
        messages=[{"role": "user", "content": prompt}],
    )

    raw = msg.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    try:
        choices = json.loads(raw.strip())
    except json.JSONDecodeError:
        return id_map, slot_map  # fail safe: keep the deterministic defaults

    new_id_map = dict(id_map)
    new_slot_map = dict(slot_map)
    for (kind, key), _name in candidates.items():
        choice = choices.get(key)
        if not choice or choice == "accept":
            continue
        alts = id_alt_map[key] if kind == "id" else slot_alt_map[key]
        picked = alts.get(choice)
        if picked is None:
            continue  # unrecognized/hallucinated choice — keep the engine's default
        overridden = ProgressionDecision(
            picked.action, picked.new_load_lbs, picked.new_reps, picked.new_sets,
            f"coach review: {picked.reason}",
        )
        if kind == "id":
            new_id_map[key] = overridden
        else:
            new_slot_map[key] = overridden

    return new_id_map, new_slot_map


def assign_weights(
    plan: dict,
    history_context: dict,
    notes: str = "",
) -> dict:
    """
    Claude assigns a starting load_lbs ONLY for exercises that have no deterministic
    value yet (cold-start: every set still shows load_lbs == 0, because neither the
    specific exercise nor anything else ever logged in its slot has history). Every
    other exercise already carries a correct, bounded value from the deterministic
    engine (app.engine.evaluation / _fill_sets) and is never sent to Claude at all —
    load-jump size and direction must never be decided by the LLM, matching every
    other progression touchpoint in this file. Claude returns a plain
    exercise_template_id -> load_lbs mapping, nothing else, so there is no JSON shape
    through which it could edit an exercise it wasn't asked about.

    history_context shape:
      {slot: {"sessions": [{week, exercise, sets: [{reps, load_lbs, completed}]}],
              "deterministic_suggestion": {action, new_load_lbs, reason} | null}}
    Included so Claude can borrow a slot-level deterministic_suggestion when a *new*
    exercise lands in a slot that has prior history under a different exercise name.
    """
    from app.engine.skeleton import DAY_TYPE_SLOTS

    workout_days = [d for d in plan["days"] if d["type"] in DAY_TYPE_SLOTS]

    def _needs_assignment(ex: dict) -> bool:
        sets = ex.get("sets") or []
        return all((s.get("load_lbs") or 0) == 0 for s in sets)

    cold_start_exercises = [
        {"exercise_template_id": ex["exercise_template_id"], "name": ex["name"], "slot": ex["slot"]}
        for day in workout_days
        for ex in day.get("exercises", [])
        if _needs_assignment(ex)
    ]

    if not cold_start_exercises:
        return plan  # every exercise already has a deterministic load — nothing for Claude to do

    assigned_by_day = {
        day["day_of_week"]: [
            {"name": ex["name"], "slot": ex["slot"], "load_lbs": ex["sets"][0]["load_lbs"]}
            for ex in day.get("exercises", [])
            if not _needs_assignment(ex)
        ]
        for day in workout_days
    }

    prompt = f"""Assign a starting training weight for these exercises with no load history yet:
{json.dumps(cold_start_exercises, indent=2, default=str)}

Weights already assigned elsewhere this week, by day (for inferring ratios — e.g. row load relative to bench):
{json.dumps(assigned_by_day, indent=2, default=str)}

History and deterministic suggestions per slot (sessions listed most-recent-first) — use a slot's
deterministic_suggestion as your starting point if present, even though the specific exercise above is new:
{json.dumps(history_context, indent=2, default=str)}

User notes: {notes or "None"}

Instructions:
1. If the exercise's slot has a deterministic_suggestion above, use that weight.
2. Otherwise, infer a starting weight from the loads already assigned to other exercises on the same day, using typical inter-exercise strength ratios (e.g. row relative to bench, curl relative to overhead press). Be conservative — it's easier to add weight next week than to recover from overreaching.
3. Round to the nearest 5 lbs. Minimum 45 lbs for any barbell compound exercise.
4. Respond with ONLY a JSON array, one entry per exercise above: [{{"exercise_template_id": "...", "load_lbs": <int>}}]. No other text."""

    msg = client.messages.create(
        model=MODEL,
        max_tokens=1000,
        system=_system_prompt(plan.get("goal", "endurance")),
        messages=[{"role": "user", "content": prompt}],
    )

    raw = msg.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    try:
        assignments = json.loads(raw.strip())
        load_by_tid = {a["exercise_template_id"]: int(a["load_lbs"]) for a in assignments}
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return plan  # fail safe: cold-start exercises keep load_lbs 0 rather than risk a bad number

    for day in plan["days"]:
        for ex in day.get("exercises", []):
            new_load = load_by_tid.get(ex.get("exercise_template_id"))
            if new_load is None or not _needs_assignment(ex):
                continue
            for s in ex.get("sets", []):
                s["load_lbs"] = new_load

    return plan


def explain_plan(plan: dict, eval_map: dict, notes: str = "") -> str:
    """Generate a plain-text trainer explanation of the week's changes."""
    changes = []
    for day in plan.get("days", []):
        for ex in day.get("exercises", []):
            p = ex.get("_progression")
            if p and (p["action"] != "hold" or p["reason"].startswith("coach review")):
                changes.append(f"- {ex['name']} ({ex['slot']}): {p['reason']}")

    prompt = f"""Goal this week: {plan['goal']}
Week: {plan['week_number']}
Notes from user: {notes or 'None'}

Progression changes made:
{chr(10).join(changes) if changes else 'No load changes — holding everything.'}

Write a short (3-5 sentence) trainer-voice summary of this week's plan.
Explain the key changes and why. Be direct, not motivational-poster style."""

    msg = client.messages.create(
        model=MODEL,
        max_tokens=400,
        system=_system_prompt(plan.get("goal", "endurance")),
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text.strip()


def _strip_progression(plan: dict) -> dict:
    """Deep-copy the plan with _progression annotations removed before sending to Claude —
    it's internal bookkeeping the model doesn't need to see or reproduce, and dropping it
    shrinks the round-trip payload meaningfully."""
    stripped = json.loads(json.dumps(plan, default=str))
    for day in stripped.get("days", []):
        for ex in day.get("exercises", []):
            ex.pop("_progression", None)
    return stripped


def _restore_progression(original_plan: dict, updated_plan: dict) -> dict:
    """Reattach _progression annotations by (day_of_week, slot) where the exercise_template_id
    didn't change — a genuine swap gets no annotation, since it belongs to a different exercise."""
    orig_by_key = {
        (day["day_of_week"], ex.get("slot")): ex
        for day in original_plan.get("days", [])
        for ex in day.get("exercises", [])
    }
    for day in updated_plan.get("days", []):
        for ex in day.get("exercises", []):
            orig_ex = orig_by_key.get((day["day_of_week"], ex.get("slot")))
            if (
                orig_ex
                and "_progression" in orig_ex
                and orig_ex.get("exercise_template_id") == ex.get("exercise_template_id")
            ):
                ex["_progression"] = orig_ex["_progression"]
    return updated_plan


def chat_edit(
    plan: dict,
    conversation: list[dict],
    user_message: str,
    slot_exercises: dict[str, list[dict]] | None = None,
) -> tuple[dict, str]:
    """
    Process a chat-based plan edit. Returns (updated_plan, assistant_reply).
    assistant_reply is always plain text suitable for the chat log.
    """
    exercises_section = ""
    if slot_exercises:
        exercises_section = f"""
Available exercises by slot (use ONLY these name/template_id pairs when swapping):
{json.dumps(slot_exercises, indent=2)}
"""

    plan_for_prompt = _strip_progression(plan)

    messages = list(conversation) + [
        {
            "role": "user",
            "content": f"""{user_message}

Current plan JSON:
{json.dumps(plan_for_prompt, indent=2, default=str)}
{exercises_section}
If you're making a change to the plan, respond in exactly this format:
EXPLANATION: <one sentence describing what changed>
```json
<complete updated plan JSON>
```

Rules for specific change types:
- Swapping an exercise: update BOTH name AND exercise_template_id using exact values from the available exercises list.
- Rearranging workout days (moving a workout from Monday to Wednesday, etc.): change the "type" field on the relevant days AND move the "exercises" array to follow. The day with the workout type must have the exercises; days with type "rest" must have an empty exercises array []. Never leave exercises on a rest day or leave a workout day empty.

If no plan change is needed, reply with plain text only.""",
        }
    ]

    msg = client.messages.create(
        model=MODEL,
        max_tokens=8000,
        system=_system_prompt(plan.get("goal", "endurance")),
        messages=messages,
    )

    reply = msg.content[0].text.strip()

    # Extract JSON from the ```json ... ``` fence if present
    if "```" in reply:
        try:
            fence_content = reply.split("```")[1]
            if fence_content.startswith("json"):
                fence_content = fence_content[4:]
            updated_plan = json.loads(fence_content.strip())

            if "days" not in updated_plan:
                raise ValueError("parsed JSON has no 'days' key")

            updated_plan.setdefault("week_number", plan["week_number"])
            updated_plan.setdefault("start_date", plan["start_date"])
            updated_plan.setdefault("goal", plan["goal"])
            updated_plan = _restore_progression(plan, updated_plan)

            explanation = reply.split("```")[0].replace("EXPLANATION:", "").strip()
            return updated_plan, explanation or "Plan updated."
        except (json.JSONDecodeError, IndexError, ValueError) as e:
            # Fail loudly rather than silently discarding the edit — a truncated or malformed
            # response should never look like a successful, ignored request.
            return plan, (
                f"Couldn't apply that edit — the model's response didn't parse as valid plan JSON "
                f"({e}). Nothing changed; try rephrasing or making a smaller request."
            )

    return plan, reply
