"""Read-only plan views. Generation and edits happen in Claude via the MCP server (app.mcp_server);
approval normally happens on the in-chat card, with the Approve button here as a fallback."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.hevy.adapter import HevyClient
from app.models import ProgramState, WeeklyPlan
from app.services import planning
from app.services.planning import PlanningError
from app.templating import templates

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
async def index(request: Request, db: Session = Depends(get_db)):
    all_plans = db.query(WeeklyPlan).order_by(desc(WeeklyPlan.week_number), desc(WeeklyPlan.id)).all()
    return templates.TemplateResponse(request, "index.html", {
        "all_plans": all_plans,
        "state": db.query(ProgramState).first(),
    })


@router.get("/plan/{plan_id}", response_class=HTMLResponse)
async def view_plan(plan_id: int, request: Request, db: Session = Depends(get_db)):
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == plan_id).first()
    if not plan:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(request, "week.html", {
        "plan": plan,
        "view": planning.plan_view(db, plan),
    })


@router.post("/plan/{plan_id}/approve")
async def approve_plan(plan_id: int, request: Request, db: Session = Depends(get_db)):
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == plan_id).first()
    if not plan:
        raise HTTPException(status_code=404)
    try:
        revision = (await request.form()).get("revision", "")
        planning.approve_and_push(db, HevyClient(settings.hevy_api_key), plan, revision)
    except PlanningError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return RedirectResponse(url=f"/plan/{plan_id}", status_code=303)
