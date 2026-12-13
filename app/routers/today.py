"""Phone-friendly page for one day's workout: last night's recovery, and a switch between the
planned workout and its lighter version. The switch is the user's approval to update Hevy."""

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.hevy.adapter import HevyClient
from app.services import health, planning
from app.services.planning import PlanningError
from app.templating import templates

router = APIRouter()


@router.get("/today", response_class=HTMLResponse)
def today_page(request: Request, day: str = "", db: Session = Depends(get_db)):
    today = date.today()
    weekday = today.strftime("%A").lower()
    plan = planning.current_plan(db, today)
    context = {"plan": plan, "today": today, "recovery": None, "options": None}
    if plan:
        selected = day.lower() or weekday
        try:
            context["options"] = planning.day_options(plan, selected)
        except PlanningError as e:
            raise HTTPException(status_code=404, detail=str(e))
        context.update(
            revision=planning.plan_revision(plan),
            days=[planning.day_options(plan, d["day_of_week"]) for d in planning.lifting_days(plan.plan_json)],
            is_today=selected == weekday,
            unpushed=bool(plan.plan_json.get("_unpushed_changes")),
        )
        if selected == weekday:
            context["recovery"] = health.recovery_last_night((plan.plan_json.get("_generation") or {}).get("profile"))
    return templates.TemplateResponse(request, "today.html", context)


@router.post("/today/{plan_id}/{day}")
def switch_day(
    plan_id: int, day: str, version: str = Form(), revision: str = Form(), db: Session = Depends(get_db),
):
    if version not in ("lighter", "planned"):
        raise HTTPException(status_code=400, detail="version must be lighter or planned")
    try:
        plan = planning.get_plan(db, plan_id)
        planning.set_day_eased(db, HevyClient(settings.hevy_api_key), plan, day, version == "lighter", revision)
    except PlanningError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return RedirectResponse(url=f"/today?day={day}", status_code=303)
