"""
Exercise opt-out: lets the user disable individual Hevy exercise_templates
(no equipment for it, don't like it) so they're excluded from slot rotation
without affecting already-logged history.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.database import get_db
from app.engine.skeleton import DAY_TYPE_SLOTS
from app.models import ExerciseProfile, ExerciseTemplate
from app.templating import templates

router = APIRouter()

# slot_key -> display label, deduped across upper/lower/push/pull/legs (same key, same label everywhere)
SLOT_LABELS: dict[str, str] = {s.key: s.label for slots in DAY_TYPE_SLOTS.values() for s in slots}

# Hevy's equipment values -> display label. Keys match the raw "equipment" field exactly
# (confirmed against a live /v1/exercise_templates response); "none" means bodyweight.
EQUIPMENT_LABELS: dict[str, str] = {
    "barbell": "Barbell",
    "dumbbell": "Dumbbell",
    "machine": "Machine",
    "kettlebell": "Kettlebell",
    "plate": "Plate",
    "resistance_band": "Resistance Band",
    "suspension": "Suspension (TRX)",
    "none": "Bodyweight",
    "other": "Other",
}


def _editable_templates_query(db: Session):
    # "running" templates are classified but never used in plan generation (running is
    # out of scope entirely) — exclude them everywhere here so toggling/profiling them
    # isn't a dead action.
    return db.query(ExerciseTemplate).filter(ExerciseTemplate.slot != "running")


def apply_profile(db: Session, profile: ExerciseProfile) -> None:
    """Overwrite the live ExerciseTemplate.enabled flags to match a saved profile.
    Shared by the /exercises loader and /generate's profile picker."""
    enabled_ids = set(profile.enabled_template_ids or [])
    for t in _editable_templates_query(db).all():
        t.enabled = t.template_id in enabled_ids


@router.get("/exercises", response_class=HTMLResponse)
async def exercises_list(request: Request, db: Session = Depends(get_db)):
    all_templates = _editable_templates_query(db).order_by(ExerciseTemplate.slot, ExerciseTemplate.name).all()

    by_slot: dict[str, list[ExerciseTemplate]] = {}
    equipment_present: set[str] = set()
    for t in all_templates:
        by_slot.setdefault(t.slot, []).append(t)
        equipment_present.add(t.equipment or "other")

    profiles = db.query(ExerciseProfile).order_by(ExerciseProfile.name).all()

    return templates.TemplateResponse(request, "exercises.html", {
        "by_slot": dict(sorted(by_slot.items())),
        "slot_labels": SLOT_LABELS,
        "equipment_labels": EQUIPMENT_LABELS,
        "equipment_present": sorted(equipment_present),
        "profiles": profiles,
    })


@router.post("/exercises")
async def exercises_save(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    checked_ids = form.getlist("enabled")
    checked_set = set(checked_ids)

    # Only touch templates the form actually rendered checkboxes for — "running" rows
    # are excluded from the page entirely, so they must be excluded from this update too,
    # otherwise their absence from checked_ids would silently disable them.
    for t in _editable_templates_query(db).all():
        t.enabled = t.template_id in checked_set

    profile_name = (form.get("profile_name") or "").strip()
    if profile_name:
        existing = db.query(ExerciseProfile).filter(ExerciseProfile.name == profile_name).first()
        if existing:
            existing.enabled_template_ids = checked_ids
            flag_modified(existing, "enabled_template_ids")
        else:
            db.add(ExerciseProfile(name=profile_name, enabled_template_ids=checked_ids))

    db.commit()
    return RedirectResponse(url="/exercises", status_code=303)


@router.post("/exercises/profiles/{profile_id}/load")
async def load_profile(profile_id: int, db: Session = Depends(get_db)):
    profile = db.query(ExerciseProfile).filter(ExerciseProfile.id == profile_id).first()
    if not profile:
        raise HTTPException(status_code=404)
    apply_profile(db, profile)
    db.commit()
    return RedirectResponse(url="/exercises", status_code=303)


@router.post("/exercises/profiles/{profile_id}/delete")
async def delete_profile(profile_id: int, db: Session = Depends(get_db)):
    profile = db.query(ExerciseProfile).filter(ExerciseProfile.id == profile_id).first()
    if profile:
        db.delete(profile)
        db.commit()
    return RedirectResponse(url="/exercises", status_code=303)
