"""FastAPI app served through Home Assistant Ingress (all UI requests use relative paths)."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import ValidationError

from .bot import BotRunner, check_telegram
from .config_manager import ConfigManager
from .dashboard_gen import render_dashboard
from .gemini_agent import GeminiAgent, GeminiUnavailable
from .ha_client import HAClient, HAError
from .log_buffer import buffer_handler
from .savings_tracker import PERIODS, SavingsService, SavingsTracker

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
INGRESS_IPS = {"172.30.32.2", "127.0.0.1", "::1"}
VERSION = os.environ.get("BUILD_VERSION", "0.1.3")


@dataclass
class Services:
    config: ConfigManager
    ha: HAClient
    savings: SavingsService
    tracker: SavingsTracker
    agent: GeminiAgent
    runner: BotRunner


def create_app(s: Services, *, restrict_ingress: bool | None = None) -> FastAPI:
    if restrict_ingress is None:
        restrict_ingress = os.environ.get("ALLOW_ALL_IPS") != "1"
    app = FastAPI(title="AI Telegram Assistant", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def ingress_only(request: Request, call_next):
        client = request.client.host if request.client else ""
        if restrict_ingress and client not in INGRESS_IPS:
            return JSONResponse({"detail": "Access only via Home Assistant Ingress"}, status_code=403)
        return await call_next(request)

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/settings")
    async def get_settings() -> dict:
        return s.config.settings.masked()

    @app.post("/api/settings")
    async def save_settings(patch: dict[str, Any] = Body(...)) -> dict:
        try:
            new, changed = await s.config.update(patch)
        except ValidationError as exc:
            errs = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            raise HTTPException(status_code=422, detail=errs) from exc
        return {"ok": True, "changed": sorted(changed), "settings": new.masked()}

    @app.get("/api/status")
    async def status() -> dict:
        ha_ok, ha_error = False, None
        try:
            ha_ok = await asyncio.wait_for(s.ha.ping(), timeout=5)
        except (HAError, asyncio.TimeoutError) as exc:
            ha_error = str(exc) or "timeout"
        return {
            "version": VERSION,
            "bot": s.runner.status,
            "home_assistant": {"ok": ha_ok, "error": ha_error},
            "savings_tracker": "connected" if s.tracker.connected else "disconnected",
            "gemini_configured": s.agent.client is not None,
        }

    @app.post("/api/test/telegram")
    async def test_telegram() -> dict:
        return await check_telegram(s.config.settings)

    @app.post("/api/test/gemini")
    async def test_gemini() -> dict:
        try:
            reply = await asyncio.wait_for(s.agent.ping(), timeout=60)
            return {"ok": True, "model": s.config.settings.model, "reply": reply}
        except GeminiUnavailable as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}

    @app.get("/api/models")
    async def models() -> dict:
        try:
            return {"ok": True, "models": await asyncio.wait_for(s.agent.list_models(), timeout=30)}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "models": []}

    @app.get("/api/areas")
    async def areas(force: bool = False) -> dict:
        try:
            data = await s.ha.get_areas(force=force)
        except HAError as exc:
            return {"ok": False, "error": str(exc), "areas": []}
        return {
            "ok": True,
            "areas": [
                {
                    "id": a.id,
                    "name": a.name,
                    "occupied": a.occupied(),
                    "entities": [
                        {
                            "entity_id": e.entity_id,
                            "name": e.name,
                            "domain": e.domain,
                            "state": e.state,
                            "device_class": e.device_class,
                        }
                        for e in a.entities
                    ],
                }
                for a in data
            ],
        }

    @app.get("/api/logs")
    async def logs(since: int = 0) -> dict:
        return {"records": buffer_handler.since(since)}

    @app.get("/api/savings")
    async def savings(period: str = "month") -> dict:
        if period not in PERIODS:
            raise HTTPException(400, f"period must be one of {list(PERIODS)}")
        report = await s.savings.build_report(period)
        return report.as_dict()

    @app.get("/api/savings.png")
    async def savings_png(period: str = "month") -> Response:
        if period not in PERIODS:
            raise HTTPException(400, f"period must be one of {list(PERIODS)}")
        report = await s.savings.build_report(period)
        png = await asyncio.to_thread(render_dashboard, report)
        return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})

    return app
