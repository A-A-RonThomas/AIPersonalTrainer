"""
Thin read-only adapter over Garmin's official Personal API client. Everything Garmin-specific
(auth, endpoints, response shapes, range limits) stays here; callers get flat per-day rows.

The API key is exchanged for a 24h bearer token, which the client caches in
~/.config/garmin/. Keys last at most a year and can't be renewed from code.
"""

from datetime import date, timedelta

import requests
from garmin_personal_api import GarminPersonalApiClient, PersonalApiAuthenticator
from garmin_personal_api.errors import GarminPersonalApiError, HttpError

MAX_DAYS_PER_CALL = 28  # tightest window among the endpoints used (sleep)
KEY_URL = "https://connect.garmin.com/app/settings/personalApiToken"


class GarminError(RuntimeError):
    """Garmin data is unavailable. The message is safe to show — it never contains credentials."""


def _windows(start: date, end: date):
    while start <= end:
        stop = min(start + timedelta(days=MAX_DAYS_PER_CALL - 1), end)
        yield start, stop
        start = stop + timedelta(days=1)


def _get(d: dict | None, *path):
    for key in path:
        d = (d or {}).get(key)
    return d


class GarminClient:
    def __init__(self, api_key: str, timeout: float = 15):
        if not api_key:
            raise GarminError("Garmin isn't set up — GARMIN_API_KEY is missing from .env.")
        self._key = api_key
        self._timeout = timeout

    def daily(self, start: date, end: date) -> list[dict]:
        """One row per calendar day, oldest first. Missing measurements are None."""
        try:
            try:
                return self._daily(start, end)
            except HttpError as e:
                if e.status_code != 401:
                    raise
                return self._daily(start, end, force_refresh=True)  # cached token revoked early
        except HttpError as e:
            if e.status_code in (401, 403):
                raise GarminError(f"Garmin rejected the API key (expired or deleted?). Create a new one at {KEY_URL}.") from e
            raise GarminError(f"Garmin returned HTTP {e.status_code}. Try again later.") from e
        except (GarminPersonalApiError, requests.RequestException, OSError) as e:
            raise GarminError(f"Couldn't reach Garmin ({type(e).__name__}). Try again later.") from e

    def _daily(self, start: date, end: date, force_refresh: bool = False) -> list[dict]:
        with PersonalApiAuthenticator(timeout=self._timeout) as auth:
            token = auth.obtain_token(self._key, force_refresh=force_refresh)

        summaries, sleeps, hrvs = {}, {}, {}
        with GarminPersonalApiClient(token.access_token, timeout=self._timeout) as api:
            for a, b in _windows(start, end):
                for r in (api.get_daily_summaries(a, b) or {}).get("data") or []:
                    summaries[r["calendarDate"]] = r
                for r in api.get_daily_sleep_summaries(a, b) or []:
                    sleeps[r["calendarDate"]] = r
                for r in (api.get_daily_hrv_summaries(a, b) or {}).get("hrvSummaries") or []:
                    hrvs[r["calendarDate"]] = r

        rows = []
        for i in range((end - start).days + 1):
            day = (start + timedelta(days=i)).isoformat()
            s, z, h = summaries.get(day), sleeps.get(day), hrvs.get(day)
            sleep_s = _get(z, "sleepTimeSeconds")
            rows.append({
                "date": day,
                "steps": _get(s, "movement", "steps", "value"),
                "step_goal": _get(s, "movement", "steps", "goal"),
                "calories_total": _get(s, "calories", "burnedTotal"),
                "calories_active": _get(s, "calories", "burnedActive"),
                "calories_resting": _get(s, "calories", "burnedResting"),
                "resting_hr": _get(s, "heartRate", "restingValue"),
                "avg_stress": _get(s, "stress", "avgLevel"),
                "body_battery_high": _get(s, "bodyBattery", "maxValue"),
                "body_battery_low": _get(s, "bodyBattery", "minValue"),
                "sleep_hours": round(sleep_s / 3600, 1) if sleep_s else None,
                "sleep_score": _get(z, "sleepScores", "overall", "value"),
                "hrv_ms": _get(h, "lastNightAvg"),
            })
        return rows
