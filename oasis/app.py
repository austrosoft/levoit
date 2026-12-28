"""Web app, login and the MCP endpoint."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field, ValidationError

from . import claude
from .account import MIN_KEY, MIN_PASSWORD, Account
from .device import DemoHumidifier, DeviceError, VeSyncHumidifier
from .rules import Rules
from .service import Service
from .store import Store
from .weather import WeatherError

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("oasis")
env = os.environ.get
STATIC = Path(__file__).parent / "static"

DEMO = env("DEMO") == "1"
MCP_TOKEN = env("MCP_TOKEN", "")
API_KEY = env("ANTHROPIC_API_KEY", "")
MODEL = env("CLAUDE_MODEL", "claude-sonnet-5-6")
CHECK_HOURS = {int(h) for h in env("CHECK_IN_HOURS", "9,21").split(",") if h.strip()}

if MCP_TOKEN and len(MCP_TOKEN) < 32:
    raise SystemExit("MCP_TOKEN must be at least 32 characters")

store = Store(env("DB_PATH", "data/oasis.db"))
account = Account(store, env("STORAGE_KEY", ""), env("RESET_LOGIN", ""))
device = DemoHumidifier() if DEMO else VeSyncHumidifier(account.vesync, env("VESYNC_DEVICE") or None)
svc = Service(store, device, env("TZ_NAME", "Europe/Zurich"), int(env("POLL_SECONDS", "120")))
if account.data and not device.ready and not DEMO:
    svc.error = "The stored VeSync login cannot be opened. Check STORAGE_KEY, or enter the login again under Rules"


# --- MCP: the same tools for Claude in the Claude app

mcp = MCPServer("Humidifier", instructions=claude.GUIDE)


@mcp.tool()
async def status() -> dict[str, Any]:
    """Current humidity, setting, phase, reason, period and any problem."""
    return await claude.call(svc, "status", {})


@mcp.tool()
async def history(hours: float = 24) -> dict[str, Any]:
    """Humidity, settings and outdoor weather over time (up to 336 hours), oldest first, plus recent events."""
    return await claude.call(svc, "history", {"hours": hours})


@mcp.tool()
async def reach() -> dict[str, Any]:
    """Where each setting would settle in this room, learned from its history, and how sure that is."""
    return await claude.call(svc, "reach", {})


@mcp.tool()
async def rules() -> dict[str, Any]:
    """The active rules, any open proposal, and what each field allows."""
    return await claude.call(svc, "rules", {})


@mcp.tool()
async def try_rules(patch: dict[str, Any], hours: float = 24) -> dict[str, Any]:
    """Simulate a rule change without applying it. Empty patch = current rules. `patch` holds only changed fields:
    mode, retry_minutes, boost, prep, hours, tank_light, periods. `periods` maps a name to its changes,
    e.g. {"periods": {"Night": {"max_mist": 4}}}."""
    return await claude.call(svc, "try_rules", {"patch": patch, "hours": hours})


@mcp.tool()
async def change_rules(patch: dict[str, Any], why: str) -> dict[str, Any]:
    """Change the rules (same patch format as try_rules). Waits for approval in the app unless the owner allowed
    direct changes. `why`: one or two plain sentences."""
    return await claude.call(svc, "change_rules", {"patch": patch, "why": why})


@mcp.tool()
async def boost(minutes: int = 30) -> dict[str, Any]:
    """Raise humidity quickly for a while, within the current period's limits."""
    return await claude.call(svc, "boost", {"minutes": minutes})


async def check_ins():
    """Comfort mode: Claude looks in at set hours."""
    while True:
        await asyncio.sleep(60)
        now = svc.now()
        stamp = now.strftime("%Y-%m-%d %H")
        if (now.hour in CHECK_HOURS and svc.controlling and store.rules().mode == "comfort"
                and store.get("check_in") != stamp):
            store.put("check_in", stamp)
            try:
                text = await claude.chat(svc, API_KEY, MODEL, [{"role": "user", "content": claude.CHECK_IN}])
                store.event("claude", text)
            except Exception as e:
                log.warning("Check-in failed: %s", type(e).__name__)


@asynccontextmanager
async def lifespan(_):
    if account.code and not DEMO:
        log.warning("Not set up yet. Open the app and enter this setup code: %s", account.code)
    tasks = [asyncio.create_task(svc.run()), asyncio.create_task(svc.weather.run())]
    if API_KEY:
        tasks.append(asyncio.create_task(check_ins()))
    try:
        if MCP_TOKEN:
            async with mcp.session_manager.run():
                yield
        else:
            yield
    finally:
        for t in tasks:
            t.cancel()
        await device.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def headers(req: Request, nxt):
    r = await nxt(req)
    r.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                      "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
                      "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                 "script-src 'self'; img-src 'self' data:; frame-ancestors 'none'"})
    return r


# --- first-time setup and login: one password, a signed cookie, a brake on guessing

fails: list[float] = []


def owner(req: Request):
    if not DEMO and not account.session_ok(req.cookies.get("session", "")):
        raise HTTPException(401, "Sign in first")


def real_only():
    if DEMO:
        raise HTTPException(404, "Not in the demo")


def start_session(resp: Response):
    age = 180 * 86400
    resp.set_cookie("session", account.sign(int(time.time()) + age), max_age=age, httponly=True, secure=True,
                    samesite="strict")


def can_store():
    if not account.can_store:
        raise HTTPException(503, f"First set STORAGE_KEY on the server, at least {MIN_KEY} random characters. "
                                 "It encrypts your VeSync login.")


class VeSyncLogin(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    vesync_password: str = Field(min_length=1, max_length=200)
    country: str = Field(default="CH", pattern="^[A-Za-z]{2}$")

    @property
    def login(self) -> tuple[str, str, str]:
        return self.email.strip(), self.vesync_password, self.country.upper()


class Setup(VeSyncLogin):
    code: str = Field(max_length=100)
    password: str = Field(max_length=200)


@app.get("/api/hello")
async def hello():
    return {"setup": not DEMO and account.data is None, "can_store": account.can_store}


@app.post("/api/setup", dependencies=[Depends(real_only), Depends(can_store)])
async def setup(s: Setup, resp: Response):
    if account.data:
        raise HTTPException(409, "Already set up. Reload and sign in.")
    if not account.code_ok(s.code):
        raise HTTPException(403, "Wrong setup code. Use the newest one in the server log.")
    if len(s.password) < MIN_PASSWORD:
        raise HTTPException(422, f"The app password needs at least {MIN_PASSWORD} characters")
    await device.sign_in(*s.login)
    if account.data:  # a second request finished first
        raise HTTPException(409, "Already set up. Reload and sign in.")
    account.create(s.password, s.login)
    start_session(resp)
    await svc.tick()
    return {"ok": True}


@app.post("/api/login", dependencies=[Depends(real_only)])
async def login(resp: Response, password: str = Body(embed=True, max_length=200)):
    global fails
    if not account.data:
        raise HTTPException(409, "Not set up yet. Reload the page.")
    fails = [t for t in fails if t > time.time() - 900]
    if len(fails) >= 10:
        raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
    if not account.password_ok(password):
        fails.append(time.time())
        raise HTTPException(401, "Wrong password")
    start_session(resp)
    return {"ok": True}


@app.post("/api/vesync", dependencies=[Depends(real_only), Depends(owner), Depends(can_store)])
async def change_vesync(v: VeSyncLogin):
    await device.sign_in(*v.login)
    account.set_vesync(v.login)
    await svc.tick()
    return {"ok": True}


class Place(BaseModel):
    place: str = Field(max_length=100)
    country: str = Field(default="CH", pattern="^[A-Za-z]{2}$")


@app.post("/api/weather", dependencies=[Depends(owner)])
async def set_weather(p: Place):
    try:
        await svc.weather.set_place(p.place, p.country.upper())
    except WeatherError as e:
        raise HTTPException(503, str(e)) from None
    return svc.weather.view(time.time())


@app.exception_handler(DeviceError)
async def device_error(_, e):
    return JSONResponse({"detail": str(e)}, 503)


@app.exception_handler(ValidationError)
async def bad_rules(_, e):
    return JSONResponse({"detail": "; ".join(x["msg"].removeprefix("Value error, ") for x in e.errors())}, 422)


Owner = [Depends(owner)]


@app.get("/api/state", dependencies=Owner)
async def state(hours: int = 24):
    since = time.time() - min(max(hours, 1), 168) * 3600
    return {"status": svc.status(), "history": store.history(since), "weather": svc.weather.view(since),
            "events": store.events(30), "rules": store.rules().model_dump(), "reach": svc.reach(),
            "proposal": next((v for v in store.versions() if v["status"] == "proposed"), None),
            "chat": bool(API_KEY), "demo": DEMO, "tz": str(svc.tz)}


class Manual(BaseModel):
    mist: int = Field(ge=0, le=9)
    warm: int = Field(ge=0, le=3)
    minutes: int = Field(default=60, ge=5, le=720)


@app.post("/api/manual", dependencies=Owner)
async def manual(m: Manual):
    await svc.manual(m.mist, m.warm, m.minutes)
    return svc.status()


@app.post("/api/do/{what}", dependencies=Owner)
async def do(what: str):
    acts = {"take_control": svc.take_control, "hand_back": svc.hand_back, "resume": svc.resume,
            "stop_boost": svc.stop_boost, "bed_early": svc.bed_early, "undo_early": svc.undo_early,
            "boost": lambda: svc.boost(store.rules().boost.minutes)}
    if what not in acts:
        raise HTTPException(404)
    await acts[what]()
    return svc.status()


@app.put("/api/rules", dependencies=Owner)
async def put_rules(body: dict = Body()):
    await svc.activate(Rules.model_validate(body), "you", "")
    return store.rules().model_dump()


@app.post("/api/try", dependencies=Owner)
async def try_out(body: dict = Body()):
    new = Rules.model_validate(body)
    return {"now": await asyncio.to_thread(svc.try_rules, store.rules()),
            "new": await asyncio.to_thread(svc.try_rules, new)}


@app.post("/api/proposal/{i}/{answer}", dependencies=Owner)
async def proposal(i: int, answer: str):
    v = store.version(i)
    if not v or v[1] != "proposed" or answer not in ("accept", "decline"):
        raise HTTPException(404, "That suggestion is no longer open")
    store.set_status(i, "accepted" if answer == "accept" else "declined")
    if answer == "accept":
        new = v[0]
        new.limits = store.rules().limits  # limits may have changed since
        await svc.activate(Rules.model_validate(new.model_dump()), "Claude", v[2])
    return {"ok": True}


class Msg(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(min_length=1, max_length=4000)


@app.post("/api/chat", dependencies=Owner)
async def chat(messages: list[Msg] = Body(embed=True, max_length=40)):
    if not API_KEY:
        raise HTTPException(503, "No API key set")
    return {"text": await claude.chat(svc, API_KEY, MODEL, [m.model_dump() for m in messages])}


@app.get("/healthz")
async def health():
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/{name}")
async def asset(name: str):
    if name not in {"app.js", "icon.svg", "icon.png", "manifest.json"}:
        raise HTTPException(404)
    return FileResponse(STATIC / name)


if MCP_TOKEN:  # last: it catches whatever is left
    app.mount("/", mcp.streamable_http_app(
        streamable_http_path=f"/mcp/{MCP_TOKEN}", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)))
