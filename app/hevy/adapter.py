"""
Thin adapter over the Hevy API v1. All Hevy I/O goes through here.
If Hevy changes or gets replaced, swap this file only.
"""

from datetime import date

import httpx

from app.engine.split import date_of

# Marks a routine as the lighter version. Workouts keep their routine's title, which is how
# the sync knows a session was eased.
LIGHT_MARK = "(light)"

HEVY_BASE = "https://api.hevyapp.com/v1"


class HevyNotFound(ValueError):
    """The resource doesn't exist in Hevy (e.g. a routine the user deleted by hand)."""


class HevyClient:
    def __init__(self, api_key: str):
        self._headers = {"api-key": api_key, "Content-Type": "application/json"}

    def _get(self, path: str, params: dict | None = None) -> dict:
        r = httpx.get(f"{HEVY_BASE}{path}", headers=self._headers, params=params, timeout=30)
        if not r.is_success:
            raise ValueError(f"Hevy {r.status_code} on GET {path}: {r.text}")
        return r.json()

    def _post(self, path: str, body: dict) -> dict:
        r = httpx.post(f"{HEVY_BASE}{path}", headers=self._headers, json=body, timeout=30)
        if not r.is_success:
            raise ValueError(f"Hevy {r.status_code} on POST {path}: {r.text}")
        return r.json()

    def _put(self, path: str, body: dict) -> dict:
        r = httpx.put(f"{HEVY_BASE}{path}", headers=self._headers, json=body, timeout=30)
        if r.status_code == 404:
            raise HevyNotFound(f"Hevy 404 on PUT {path}: {r.text}")
        if not r.is_success:
            raise ValueError(f"Hevy {r.status_code} on PUT {path}: {r.text}")
        return r.json()

    # ------------------------------------------------------------------ #
    # Workouts                                                             #
    # ------------------------------------------------------------------ #

    def get_workouts(self, page: int = 1, page_size: int = 10) -> dict:
        return self._get("/workouts", {"page": page, "pageSize": page_size})

    def get_all_workouts(self) -> list[dict]:
        """Fetch all workouts, paginating until done."""
        workouts = []
        page = 1
        while True:
            data = self.get_workouts(page=page, page_size=10)
            batch = data.get("workouts", [])
            workouts.extend(batch)
            if len(batch) < 10:
                break
            page += 1
        return workouts

    def get_exercise_history(self, exercise_template_id: str, page: int = 1) -> dict:
        return self._get(f"/exercise_history/{exercise_template_id}", {"page": page, "pageSize": 10})

    # ------------------------------------------------------------------ #
    # Exercise templates                                                   #
    # ------------------------------------------------------------------ #

    def get_exercise_templates(self, page: int = 1) -> dict:
        return self._get("/exercise_templates", {"page": page, "pageSize": 100})

    def get_all_exercise_templates(self) -> list[dict]:
        templates = []
        page = 1
        while True:
            data = self.get_exercise_templates(page=page)
            batch = data.get("exercise_templates", [])
            templates.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return templates

    # ------------------------------------------------------------------ #
    # Routines                                                             #
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Body measurements                                                    #
    # ------------------------------------------------------------------ #

    def get_all_body_measurements(self) -> list[dict]:
        """Fetch all body measurements from Hevy, paginating until done."""
        entries = []
        page = 1
        while True:
            data = self._get("/body_measurements", {"page": page, "pageSize": 10})
            batch = data.get("body_measurements", [])
            entries.extend(batch)
            if page >= data.get("page_count", 1):
                break
            page += 1
        return entries

    # ------------------------------------------------------------------ #
    # Routines                                                             #
    # ------------------------------------------------------------------ #

    def get_routines(self) -> list[dict]:
        return self._get("/routines").get("routines", [])

    def create_routine(self, routine: dict) -> dict:
        return self._post("/routines", {"routine": routine})

    def update_routine(self, routine_id: str, routine: dict) -> dict:
        return self._put(f"/routines/{routine_id}", {"routine": routine})

    # ------------------------------------------------------------------ #
    # Plan → Hevy routine conversion                                       #
    # ------------------------------------------------------------------ #

    def _day_to_routine(self, day: dict, plan: dict) -> dict:
        """Convert a single training day to a Hevy routine payload."""
        day_date = date_of(date.fromisoformat(plan["start_date"]), day["day_of_week"])
        date_str = f"{day_date.strftime('%b')} {day_date.day}"  # e.g. "Jun 16"

        day_type = day["type"].capitalize()
        light = f" {LIGHT_MARK}" if day.get("eased") else ""
        title = f"W{plan['week_number']} {day_type}{light} — {date_str}"

        def _to_hevy_set(s: dict) -> dict:
            if s.get("duration_minutes") is not None:
                return {
                    "type": "normal",
                    "weight_kg": None,
                    "reps": None,
                    "distance_meters": None,
                    "duration_seconds": s["duration_minutes"] * 60,
                    "custom_metric": None,
                }
            return {
                "type": "normal",
                "weight_kg": s["load_lbs"] / 2.2046,
                "reps": s["reps"],
                "distance_meters": None,
                "duration_seconds": None,
                "custom_metric": None,
            }

        def _notes(ex: dict) -> str | None:
            """Routine sets have no RPE field, so the target goes in the exercise's notes."""
            rpe = next((st.get("rpe_target") for st in ex["sets"] if st.get("rpe_target") is not None), None)
            return f"Target RPE {rpe:g}" if rpe is not None else None

        exercises = [
            {
                "exercise_template_id": ex["exercise_template_id"],
                "superset_id": ex.get("superset_id"),
                "notes": _notes(ex),
                "sets": [_to_hevy_set(s) for s in ex["sets"]],
            }
            for ex in day["exercises"]
        ]
        return {"title": title, "folder_id": None, "exercises": exercises}

    def push_plan(self, plan: dict, routine_ids: dict | None = None) -> list[dict]:
        """Push each training day as a separate Hevy routine. Returns list of API results."""
        routine_ids = routine_ids or {}
        results = []
        for day in plan["days"]:
            if day["type"] == "rest":
                continue
            day_key = day["day_of_week"]
            results.append({"day": day_key, "result": self.push_day(day, plan, routine_ids.get(day_key))})
        return results

    def push_day(self, day: dict, plan: dict, routine_id: str | None) -> dict:
        """Update the day's routine, or create it if there isn't one (any more)."""
        routine = self._day_to_routine(day, plan)
        if routine_id:
            try:
                return self.update_routine(routine_id, routine)
            except HevyNotFound:
                pass
        return self.create_routine(routine)
