"""
Garmin-derived numbers, computed here so Claude never does the arithmetic.

Recovery is supporting evidence for Claude's prescriptions, never a reason on its own: it never
reaches the validator or the engine, good recovery can't justify doing more, and no Garmin data
means planning carries on.
"""

from datetime import date, timedelta
from typing import Callable

from app.config import settings
from app.garmin.adapter import GarminClient, GarminError

MAX_RANGE_DAYS = 90
RECENT_DAYS, BASELINE_DAYS, MIN_RECENT, MIN_BASELINE = 7, 28, 4, 10

# A metric counts as a warning sign when the recent average is this far off the user's own normal.
HRV_RATIO_LOW = 0.90
SLEEP_SHORT_HOURS = 6.0
SLEEP_DROP_HOURS = 0.75
RESTING_HR_RISE = 4

# One night swings far more than a weekly average, so the cutoffs for a single night are wider.
NIGHT_HRV_RATIO_LOW = 0.85
NIGHT_SLEEP_SHORT_HOURS = 5.0
NIGHT_SLEEP_DROP_HOURS = 1.0
NIGHT_RESTING_HR_RISE = 5


def _avg(rows: list[dict], key: str, digits: int = 0) -> float | int | None:
    vals = [r[key] for r in rows if r[key] is not None]
    if not vals:
        return None
    mean = round(sum(vals) / len(vals), digits)
    return mean if digits else int(mean)


def _client() -> GarminClient:
    return GarminClient(settings.garmin_api_key)


def daily_health(start: date | None, end: date | None) -> dict:
    """Per-day rows plus averages. Averages skip today, whose totals are still accumulating."""
    today = date.today()
    end = min(end or today, today)
    start = start or end - timedelta(days=6)
    if start > end:
        raise GarminError("start_date must be on or before end_date, and not in the future.")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise GarminError(f"Ask for at most {MAX_RANGE_DAYS} days at a time.")

    rows = _client().daily(start, end)
    for r in rows:
        r["partial"] = r["date"] == today.isoformat()
    complete = [r for r in rows if not r["partial"]]
    return {
        "days": rows,
        "averages_complete_days": {
            "days_with_steps": sum(r["steps"] is not None for r in complete),
            **{k: _avg(complete, k) for k in ("steps", "calories_total", "calories_active", "resting_hr", "hrv_ms", "sleep_score")},
            "sleep_hours": _avg(complete, "sleep_hours", 1),
        },
    }


def summarize_recovery(rows: list[dict]) -> dict:
    """Last 7 days against the 28 before them (rows oldest first)."""
    recent, baseline = rows[-RECENT_DAYS:], rows[:-RECENT_DAYS][-BASELINE_DAYS:]
    metrics, signs, judged = {}, [], 0
    for key, digits in (("hrv_ms", 0), ("sleep_hours", 1), ("resting_hr", 0)):
        now, normal = _avg(recent, key, digits), _avg(baseline, key, digits)
        metrics[key] = {"last_7_days": now, "normal": normal}
        enough = (sum(r[key] is not None for r in recent) >= MIN_RECENT
                  and sum(r[key] is not None for r in baseline) >= MIN_BASELINE)
        if not enough:
            continue
        judged += 1
        if key == "hrv_ms" and now <= normal * HRV_RATIO_LOW:
            signs.append(f"HRV averaging {now} ms vs a normal {normal}")
        elif key == "sleep_hours" and (now < SLEEP_SHORT_HOURS or now <= normal - SLEEP_DROP_HOURS):
            signs.append(f"sleep averaging {now} h vs a normal {normal}")
        elif key == "resting_hr" and now >= normal + RESTING_HR_RISE:
            signs.append(f"resting HR averaging {now} vs a normal {normal}")

    status = "unknown" if judged < 2 else {0: "normal", 1: "mixed"}.get(len(signs), "low")
    return {"status": status, "warning_signs": signs, "metrics": metrics}


def summarize_last_night(rows: list[dict]) -> dict:
    """The last row (today, which holds last night's sleep) against the 28 days before it."""
    tonight, baseline = rows[-1], rows[:-1][-BASELINE_DAYS:]
    metrics, signs, judged = {}, [], 0
    for key, digits in (("hrv_ms", 0), ("sleep_hours", 1), ("resting_hr", 0)):
        now, normal = tonight[key], _avg(baseline, key, digits)
        metrics[key] = {"last_night": now, "normal": normal}
        if now is None or sum(r[key] is not None for r in baseline) < MIN_BASELINE:
            continue
        judged += 1
        if key == "hrv_ms" and now <= normal * NIGHT_HRV_RATIO_LOW:
            signs.append(f"HRV {now} ms vs a normal {normal}")
        elif key == "sleep_hours" and (now < NIGHT_SLEEP_SHORT_HOURS or now <= normal - NIGHT_SLEEP_DROP_HOURS):
            signs.append(f"{now} h of sleep vs a normal {normal}")
        elif key == "resting_hr" and now >= normal + NIGHT_RESTING_HR_RISE:
            signs.append(f"resting HR {now} vs a normal {normal}")

    # Resting HR alone shows up before the watch has synced the night, so sleep or HRV is required.
    synced = tonight["hrv_ms"] is not None or tonight["sleep_hours"] is not None
    status = "unknown" if judged < 2 or not synced else {0: "normal", 1: "mixed"}.get(len(signs), "low")
    return {"status": status, "warning_signs": signs, "metrics": metrics}


def recovery_last_night(profile: str | None) -> dict:
    """How last night compares with normal, for deciding on today's workout. Never raises."""
    return _recovery(profile, BASELINE_DAYS + 1, summarize_last_night)


def recovery_for_plan(profile: str | None) -> dict:
    """Recovery context for prepare_week. Never raises — planning must work without Garmin."""
    return _recovery(profile, RECENT_DAYS + BASELINE_DAYS, summarize_recovery)


def _recovery(profile: str | None, days: int, summarize: Callable[[list[dict]], dict]) -> dict:
    if not settings.garmin_api_key:
        return {"status": "unavailable", "reason": "Garmin isn't set up."}
    if profile and profile.lower() != settings.garmin_profile.strip().lower():
        return {"status": "unavailable", "reason": f"The connected Garmin account isn't {profile}'s."}
    today = date.today()
    try:
        return summarize(_client().daily(today - timedelta(days=days - 1), today))
    except GarminError as e:
        return {"status": "unavailable", "reason": str(e)}
