"""HTTP + WebSocket API and the operator console."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .core import City
from .fleet import REPORT_INTERVAL_S

log = logging.getLogger("citypulse")
WEB = Path(__file__).parent / "web"


# ---------------------------------------------------------------------------- settings
class Settings:
    def __init__(self) -> None:
        self.db_path = os.environ.get("CITYPULSE_DB", ":memory:")
        self.tick_s = float(os.environ.get("CITYPULSE_TICK_S", str(REPORT_INTERVAL_S)))
        self.operator_token = os.environ.get("OPERATOR_TOKEN") or None
        self.ingest_key = os.environ.get("INGEST_KEY") or None
        self.run_loop = os.environ.get("CITYPULSE_LOOP", "1") == "1"


# ---------------------------------------------------------------------------- request models
class ActionIn(BaseModel):
    action: Literal["acknowledge", "dispatch", "resolve", "comment"]
    note: str = Field("", max_length=500)
    actor: str = Field("operator", max_length=40)


class ScenarioIn(BaseModel):
    name: str = Field(..., max_length=40)
    zone: str = Field(..., max_length=8)


class ComplaintIn(BaseModel):
    category: str = Field(..., max_length=20)
    text: str = Field(..., min_length=5, max_length=500)
    lat: float | None = Field(None, ge=28.3, le=28.8)
    lon: float | None = Field(None, ge=77.1, le=77.6)


class TelemetryItem(BaseModel):
    device_id: str = Field(..., max_length=40)
    ts: float | None = None
    metrics: dict[str, float]


# ---------------------------------------------------------------------------- helpers
class RateLimiter:
    def __init__(self, limit: int, window_s: float):
        self.limit, self.window = limit, window_s
        self.hits: dict[str, deque] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            raise HTTPException(429, f"Too many requests. Try again in {int(self.window - (now - q[0])) + 1} s.")
        q.append(now)


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")


class Hub:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()

    async def broadcast(self, message: dict) -> None:
        dead = []
        for ws in list(self.clients):
            try:
                await asyncio.wait_for(ws.send_json(message), timeout=3)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)


def live_payload(city: City, events: list[dict]) -> dict:
    return {
        "kind": "update",
        "summary": city.summary(),
        "devices": [{"id": d["id"], "health": d["health"], "values": d["values"]} for d in city.devices()],
        "incidents": [e["data"] for e in events if e["kind"] == "incident"],
    }


# ---------------------------------------------------------------------------- app
def create_app(settings: Settings | None = None, city: City | None = None) -> FastAPI:
    settings = settings or Settings()
    hub = Hub()
    limits = {
        "scenario": RateLimiter(12, 600),
        "complaint": RateLimiter(5, 600),
        "action": RateLimiter(120, 600),
        "route": RateLimiter(10, 600),
    }

    async def loop(app: FastAPI) -> None:
        c: City = app.state.city
        while True:
            started = time.monotonic()
            try:
                await asyncio.to_thread(c.tick)
                events = c.drain_events()
                if hub.clients:
                    await hub.broadcast(await asyncio.to_thread(live_payload, c, events))
            except Exception:
                log.exception("tick failed")
            await asyncio.sleep(max(0.5, settings.tick_s - (time.monotonic() - started)))

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.city = city or City(settings.db_path)
        task = asyncio.create_task(loop(app)) if settings.run_loop else None
        log.info("CityPulse %s up: %d devices", __version__, len(app.state.city.engine.devices))
        yield
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(
        title="CityPulse",
        version=__version__,
        lifespan=lifespan,
        description="Integrated command & control for city IoT: sense, analyse, decide, act.",
    )

    def get_city(request: Request) -> City:
        return request.app.state.city

    def operator(authorization: str | None = Header(None)) -> None:
        if settings.operator_token is None:
            return  # open public demo
        token = (authorization or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token, settings.operator_token):
            raise HTTPException(401, "Operator token required")

    def ingest_auth(x_api_key: str | None = Header(None)) -> None:
        if settings.ingest_key is None:
            return
        if not hmac.compare_digest(x_api_key or "", settings.ingest_key):
            raise HTTPException(401, "Invalid X-Api-Key")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return resp

    # ------------------------------------------------------------------ pages
    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/track", include_in_schema=False)
    def track_page():
        return FileResponse(WEB / "track.html", headers={"Cache-Control": "no-cache"})

    @app.get("/health", tags=["ops"])
    def health(c: City = Depends(get_city)):
        last = max(c.engine.last_seen.values(), default=0)
        return {
            "status": "ok",
            "version": __version__,
            "devices": len(c.engine.devices),
            "last_data_age_s": round(time.time() - last, 1) if last else None,
        }

    @app.get("/metrics", tags=["ops"], response_class=PlainTextResponse)
    def metrics(c: City = Depends(get_city)):
        s = c.summary()
        lines = [
            "# TYPE citypulse_devices gauge",
            *[f'citypulse_devices{{state="{k}"}} {v}' for k, v in s["devices"].items() if k != "total"],
            "# TYPE citypulse_incidents_open gauge",
            *[f'citypulse_incidents_open{{category="{k}"}} {v}' for k, v in s["incidents"]["by_category"].items()],
            "# TYPE citypulse_incidents_sla_breached gauge",
            f"citypulse_incidents_sla_breached {s['incidents']['sla_breached']}",
            f"citypulse_websocket_clients {len(hub.clients)}",
        ]
        if s["kpi"]["city_aqi"] is not None:
            lines.append(f"citypulse_city_aqi {s['kpi']['city_aqi']}")
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------ read API
    @app.get("/api/v1/summary", tags=["overview"])
    def summary(c: City = Depends(get_city)):
        return c.summary()

    @app.get("/api/v1/catalogue", tags=["overview"])
    def catalogue(c: City = Depends(get_city)):
        return c.catalogue()

    @app.get("/api/v1/devices", tags=["devices"])
    def devices(type: str | None = None, zone: str | None = None, c: City = Depends(get_city)):
        return [d for d in c.devices() if (type is None or d["type"] == type) and (zone is None or d["zone"] == zone)]

    @app.get("/api/v1/devices/{device_id}", tags=["devices"])
    def device(device_id: str, hours: float = Query(12, gt=0, le=24), c: City = Depends(get_city)):
        d = c.device_detail(device_id, hours)
        if d is None:
            raise HTTPException(404, "Device not found")
        return d

    @app.get("/api/v1/incidents", tags=["incidents"])
    def incidents(
        status: str | None = None,
        active: bool = False,
        category: str | None = None,
        limit: int = Query(200, ge=1, le=1000),
        c: City = Depends(get_city),
    ):
        return c.incidents.list(status=status, active=active, category=category, limit=limit)

    @app.get("/api/v1/incidents/{incident_id}", tags=["incidents"])
    def incident(incident_id: int, c: City = Depends(get_city)):
        try:
            return c.incidents.get(incident_id, with_log=True)
        except KeyError:
            raise HTTPException(404, "Incident not found") from None

    @app.get("/api/v1/audit", tags=["incidents"])
    def audit(limit: int = Query(50, ge=1, le=500), c: City = Depends(get_city)):
        return c.db.all(
            "SELECT l.ts, l.actor, l.action, l.note, i.ref, i.title FROM incident_log l "
            "JOIN incidents i ON i.id=l.incident_id ORDER BY l.id DESC LIMIT ?",
            (limit,),
        )

    @app.get("/api/v1/work-orders", tags=["field"])
    def work_orders(limit: int = Query(50, ge=1, le=500), c: City = Depends(get_city)):
        from .db import loads

        return [
            {**r, "payload": loads(r["payload"])}
            for r in c.db.all("SELECT * FROM work_orders ORDER BY id DESC LIMIT ?", (limit,))
        ]

    # ------------------------------------------------------------------ operator actions
    @app.post("/api/v1/incidents/{incident_id}/actions", tags=["incidents"], dependencies=[Depends(operator)])
    def incident_action(incident_id: int, body: ActionIn, request: Request, c: City = Depends(get_city)):
        limits["action"].check(client_ip(request))
        try:
            return c.act(incident_id, body.action, body.actor or "operator", body.note)
        except KeyError:
            raise HTTPException(404, "Incident not found") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/v1/scenarios", tags=["demo"], dependencies=[Depends(operator)])
    def scenario(body: ScenarioIn, request: Request, c: City = Depends(get_city)):
        limits["scenario"].check(client_ip(request))
        try:
            return c.start_scenario(body.name, body.zone)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None

    @app.get("/api/v1/waste/plan", tags=["field"])
    def waste_plan(
        threshold: float = Query(70, ge=30, le=100),
        horizon_h: float = Query(4, ge=0, le=12),
        c: City = Depends(get_city),
    ):
        return c.waste_plan(threshold, horizon_h)

    @app.post("/api/v1/waste/dispatch", tags=["field"], dependencies=[Depends(operator)])
    def waste_dispatch(request: Request, c: City = Depends(get_city)):
        limits["route"].check(client_ip(request))
        return c.dispatch_route()

    # ------------------------------------------------------------------ citizens
    @app.post("/api/v1/complaints", tags=["citizens"], status_code=201)
    def complaint(body: ComplaintIn, request: Request, c: City = Depends(get_city)):
        limits["complaint"].check(client_ip(request))
        try:
            inc = c.complaint(body.category, body.text.strip(), body.lat, body.lon)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        return {
            "ref": inc["ref"],
            "status": inc["status"],
            "team": inc["team"],
            "due_by": inc["due_at"],
            "track_url": f"/track?ref={inc['ref']}",
        }

    @app.get("/api/v1/complaints/{ref}", tags=["citizens"])
    def track(ref: str, c: City = Depends(get_city)):
        inc = c.incidents.by_ref(ref.strip().upper())
        if inc is None or inc["source"] != "citizen":
            raise HTTPException(404, "No complaint with that reference")
        # citizens see progress, not internal notes
        return {
            "ref": inc["ref"],
            "title": inc["title"],
            "status": inc["status"],
            "team": inc["team"],
            "opened_at": inc["opened_at"],
            "due_at": inc["due_at"],
            "resolved_at": inc["resolved_at"],
            "timeline": [
                {"ts": e["ts"], "status": e["action"]}
                for e in inc["log"]
                if e["action"] in ("opened", "acknowledged", "dispatched", "resolved")
            ],
        }

    # ------------------------------------------------------------------ integrations
    @app.post("/api/v1/integrations/trafficlens", tags=["integrations"], dependencies=[Depends(ingest_auth)])
    def trafficlens(event: dict, device_id: str | None = None, c: City = Depends(get_city)):
        """Point TrafficLens' `--webhook` here. Unknown cameras can be mapped with `?device_id=CAM-Z18-01`."""
        return c.trafficlens_event(event, device_id=device_id)

    @app.post("/api/v1/telemetry", tags=["integrations"], dependencies=[Depends(ingest_auth)])
    def telemetry(items: list[TelemetryItem], c: City = Depends(get_city)):
        if len(items) > 1000:
            raise HTTPException(413, "At most 1000 readings per request")
        return {"accepted": c.ingest_external([i.model_dump() for i in items])}

    # ------------------------------------------------------------------ live
    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        if len(hub.clients) >= 200:
            await websocket.close(code=1013)
            return
        hub.clients.add(websocket)
        try:
            await websocket.send_json(await asyncio.to_thread(live_payload, websocket.app.state.city, []))
            while True:
                await websocket.receive_text()  # keep-alive pings from the browser
        except WebSocketDisconnect:
            pass
        finally:
            hub.clients.discard(websocket)

    return app
