import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from .db import init_db
from .routes import agents, calls, internal, webhook
from .seed import seed_default_agent

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

WEB_DIR = Path(__file__).resolve().parents[2] / "web"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await init_db()
    await seed_default_agent()
    yield


app = FastAPI(title="Voice Agent Backend", lifespan=lifespan)
app.include_router(agents.router)
app.include_router(calls.router)
app.include_router(internal.router)
app.include_router(webhook.router)


@app.middleware("http")
async def no_cache_web(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/web"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/health", tags=["system"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
async def index() -> RedirectResponse:
    return RedirectResponse("/web/")


app.mount("/web", StaticFiles(directory=WEB_DIR, html=True, check_dir=False), name="web")
