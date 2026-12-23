"""Who can do what: the key on /mcp, the tools Claude sees, and the web pages."""

import asyncio
import json
from datetime import date

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client import advertise
from mcp.server.apps import APP_MIME_TYPE, EXTENSION_ID
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

import app.mcp_server.server as server
from app import main
from app.mcp_server.auth import RequireApiKey
from app.services import health
from conftest import approved_plan, workout

KEY = "k" * 43


# The key

@pytest.fixture
def guarded():
    inner = Starlette(routes=[Route("/mcp", lambda _: PlainTextResponse("in"), methods=["GET", "POST", "DELETE"])])
    return TestClient(RequireApiKey(inner, KEY))


def test_the_right_key_gets_in(guarded):
    assert guarded.post("/mcp", headers={"Authorization": f"Bearer {KEY}"}).text == "in"


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer "}, {"Authorization": f"Bearer {KEY[:-1]}"}, {"Authorization": f"Bearer {KEY}x"},
    {"Authorization": f"Basic {KEY}"}, {"Host": "localhost:8001"},  # Host is whatever the caller says it is
])
def test_anything_else_does_not(guarded, method, headers):
    assert guarded.request(method, "/mcp", headers=headers).status_code == 401


def test_the_app_will_not_go_public_without_a_real_key(monkeypatch):
    monkeypatch.setattr(main.settings, "mcp_public_host", "trainer.example")
    with pytest.raises(RuntimeError, match="refusing"):
        main._transport_security()
    with pytest.raises(ValueError):
        RequireApiKey(None, "short")


# Claude's tools

def with_client(run):
    async def session():
        async with Client(server.mcp, extensions=[advertise(EXTENSION_ID, {"mimeTypes": [APP_MIME_TYPE]})]) as client:
            return await run(client)
    return asyncio.run(session())


def text(result):
    return "\n".join(c.text for c in result.content if c.type == "text")


def test_tools_that_write_to_hevy_are_hidden_from_the_model():
    async def run(client):
        return (await client.list_tools()).tools
    app_only = {t.name for t in with_client(run) if ((t.meta or {}).get("ui") or {}).get("visibility") == ["app"]}
    assert app_only == {"approve_week", "switch_workout"}


def test_a_week_from_plan_to_approval(db, hevy, set_today, monkeypatch):
    set_today(2026, 12, 12)
    monkeypatch.setattr(health, "recovery_for_plan", lambda _: {"status": "normal"})

    async def run(client):
        async def call(name, **args):
            result = await client.call_tool(name, args)
            assert not result.is_error, text(result)
            return result

        menu = json.loads(text(await call("prepare_week")))
        assert menu["limits"]["reps"]["compound"] == [6, 12] and menu["exercise_evidence"] == {}
        picks = {d["day_of_week"]: {s["slot"]: s["options"][0]["template_id"] for s in d["slots"]} for d in menu["days"]}
        chosen = json.loads(text(await call("choose_exercises", plan_id=menu["plan_id"], picks=picks)))
        week = [dict(day=i["day"], slot=i["slot"], template_id=i["template_id"], sets=3, reps=8, load_lbs=50,
                     target_rpe=8, reason="test") for i in chosen["exercises"]]
        bad = await client.call_tool("finalize_week", {"plan_id": menu["plan_id"], "prescriptions": week[1:]})
        assert bad.is_error and '"rule": "missing"' in text(bad)
        card = (await call("finalize_week", plan_id=menu["plan_id"], prescriptions=week, trainer_notes="Go.")).structured_content
        assert {e["load_lbs"] for d in card["days"] for e in d["exercises"]} == {50}
        assert hevy.calls == []
        approved = await call("approve_week", plan_id=menu["plan_id"], revision=card["revision"])
        assert approved.structured_content["status"] == "approved"
    with_client(run)
    assert len(hevy.calls) == 4


def test_claude_can_see_what_was_actually_lifted(db, hevy, set_today):
    set_today(2026, 12, 19)
    approved_plan(db, 4, date(2026, 12, 13), {"wednesday": ("upper", {"chest_compound-1": (3, 7, 165)})})
    hevy.workouts = [
        workout("W4 Upper — Dec 16", "2026-12-16T17:00:00+00:00", {"chest_compound-1": [(7, 185), (7, 185), (5, 185)]}),
        workout("Old lift", "2026-10-01T17:00:00+00:00", {"bicep-1": [(10, 50)]}),
    ]

    async def run(client):
        result = await client.call_tool("get_workout_history", {"days": 14})
        return json.loads(text(result))
    assert with_client(run)["sessions"] == [{
        "date": "2026-12-16", "week": 4, "exercise": "chest_compound-1",
        "done": "7x185, 7x185, 5x185", "planned": "3x7 @ 165",
    }]
    assert hevy.calls == []


# The web pages

def test_pages_load_and_the_today_page_can_switch(db, hevy, set_today, monkeypatch):
    set_today(2026, 12, 13)
    monkeypatch.setattr(health, "recovery_last_night", lambda _: {"status": "unavailable", "reason": "Garmin is down."})
    web = TestClient(main.app)
    assert "No approved week" in web.get("/today").text

    plan = approved_plan(db, 4, date(2026, 12, 13), {"sunday": ("upper", {"bicep-1": (3, 10, 50)})})
    for path in ("/", "/today", "/today?day=tuesday", f"/plan/{plan.id}", "/setup", "/exercises", "/weight"):
        assert web.get(path).status_code == 200, path

    url, revision = f"/today/{plan.id}/sunday", server.planning.plan_revision(plan)
    assert web.post(url, data={"version": "lighter", "revision": "stale"}).status_code == 400
    assert hevy.calls == []
    assert web.post(url, data={"version": "lighter", "revision": revision}, follow_redirects=False).status_code == 303
    assert hevy.titles == [("PUT", "W4 Upper (light) — Dec 13")]


def test_the_instructions_put_claude_in_charge_of_the_numbers_inside_the_limits():
    from app.mcp_server.instructions import INSTRUCTIONS
    text_ = " ".join(INSTRUCTIONS.split()).lower()
    for gone in ("never write sets", "you never write", "never more aggressive than the engine",
                 "bounded review", "cold_start_loads", "accept"):
        assert gone not in text_, gone
    for rule in ("several sessions, not one good or bad day", "actually lifted, not what was planned",
                 "engine_suggestion is a reference", "work the load out from the current e1rm",
                 "never a reason on its own", "it never justifies a deload by itself", "missing or low confidence",
                 "fix every listed error and call finalize_week again",
                 "you can never approve a week, push anything to hevy", "never say or imply you have done them"):
        assert rule in text_, rule
