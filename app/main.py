from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.routers import chat, exercises, plan, setup, weight

app = FastAPI(title="AI Trainer")

app.include_router(plan.router)
app.include_router(chat.router)
app.include_router(setup.router)
app.include_router(weight.router)
app.include_router(exercises.router)
