"""
Garmin-derived numbers, computed here so Claude never does the arithmetic.

Recovery is context for Claude's downgrade-only review. It never reaches the progression
engine: good recovery can't push a lift further, and no Garmin data means planning carries on.
"""

from datetime import date, timedelta

from app.config import settings
from app.garmin.adapter import GarminClient, GarminError

MAX_RANGE_DAYS = 90
RECENT_DAYS, BASELINE_DAYS, MIN_RECENT, MIN_BASELINE = 7, 28, 4, 10

# A metric counts as a warning sign when the recent average is this far off the user's own normal.
HRV_RATIO_LOW = 0.90
SLEEP_SHORT_HOURS = 6.0
SLEEP_DROP_HOURS = 0.75
RESTING_HR_RISE = 4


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


def recovery_for_plan(profile: str | None) -> dict:
    """Recovery context for prepare_week. Never raises — planning must work without Garmin."""
    if not settings.garmin_api_key:
        return {"status": "unavailable", "reason": "Garmin isn't set up."}
    if profile and profile.lower() != settings.garmin_profile.strip().lower():
        return {"status": "unavailable", "reason": f"The connected Garmin account isn't {profile}'s."}
    today = date.today()
    try:
        return summarize_recovery(_client().daily(today - timedelta(days=RECENT_DAYS + BASELINE_DAYS - 1), today))
    except GarminError as e:
        return {"status": "unavailable", "reason": str(e)}
