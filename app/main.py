"""FastAPI app: background JNAP poller + GUI + JSON API + optional MQTT."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

import base64
import binascii
import time

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from . import control
from .events import EventStore
from .health import ClientHealth
from .jnap import JNAPClient, JNAPError
from .mqtt_pub import MQTTPublisher
from .poller import State, poll


def _password() -> str:
    # Docker secret first, then env var.
    sf = os.getenv("ROUTER_PASSWORD_FILE", "/run/secrets/router_password")
    if Path(sf).exists():
        return Path(sf).read_text().strip()
    return os.getenv("ROUTER_PASSWORD", "")


ROUTER_URL = os.getenv("ROUTER_URL", "http://192.168.1.1")
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "30"))
# Fast tier: live data. Slow tier: config/diagnostics (leases, security, radio,
# firmware, speedtest) — polled less often to spare the router.
FAST_INTERVAL = float(os.getenv("FAST_INTERVAL", str(POLL_INTERVAL)))
SLOW_INTERVAL = float(os.getenv("SLOW_INTERVAL", "300"))
MQTT_HOST = os.getenv("MQTT_HOST")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USERNAME")
MQTT_PASS = os.getenv("MQTT_PASSWORD")
ALLOW_WRITES = os.getenv("ALLOW_WRITES", "false").lower() in ("1", "true", "yes")
AUTH_TOKEN = os.getenv("AUTH_TOKEN", "").strip()   # if set, gates write endpoints

DATA_DIR = os.getenv("DATA_DIR", "/data")

_state = State()
_state.error = "no poll yet"
_client: JNAPClient | None = None   # shared master client, set in lifespan
_events = EventStore(DATA_DIR)
_health = ClientHealth()
_last_ok = 0.0   # time of the last successful poll (for a tolerant healthcheck)
# The service is "healthy" as long as it polled OK within this window; a single
# router hiccup no longer flaps the container down in uptime monitors.
HEALTH_GRACE = float(os.getenv("HEALTH_GRACE", str(max(180.0, FAST_INTERVAL * 4))))


_SLOW_FIELDS = ("security", "radio", "firmware", "speedtest", "leases")


async def _loop(client: JNAPClient, pub: MQTTPublisher | None) -> None:
    global _state, _last_ok
    last_slow = 0.0
    slow_cache: dict = {}
    while True:
        now = time.time()
        do_slow = (now - last_slow) >= SLOW_INTERVAL
        _state = await poll(client, include_slow=do_slow)
        if _state.ok:
            _last_ok = now
        if do_slow and _state.ok:
            last_slow = now
            slow_cache = {k: getattr(_state, k) for k in _SLOW_FIELDS}
        # carry the slow tier forward on fast cycles (or a failed slow poll)
        for k, v in slow_cache.items():
            if not getattr(_state, k):
                setattr(_state, k, v)
        try:
            _events.update(_state)
            _health.update(_state.clients)
            for mac, node in _health.take_new_flapping():
                _events.record("client_flapping", mac=mac, node=node)
        except Exception as exc:  # noqa: BLE001
            print(f"[events] update failed: {exc}", flush=True)
        if pub:
            try:
                pub.publish(_state)
            except Exception as exc:  # noqa: BLE001
                print(f"[mqtt] publish failed: {exc}", flush=True)
        await asyncio.sleep(FAST_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _client
    client = JNAPClient(ROUTER_URL, _password())
    _client = client
    pub = None
    if MQTT_HOST:
        try:
            pub = MQTTPublisher(MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASS)
            pub.connect()
            print(f"[mqtt] connected to {MQTT_HOST}:{MQTT_PORT}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[mqtt] disabled, connect failed: {exc}", flush=True)
            pub = None
    task = asyncio.create_task(_loop(client, pub))
    try:
        yield
    finally:
        task.cancel()
        if pub:
            pub.close()
        await client.aclose()


app = FastAPI(title="JNAP Velop", lifespan=lifespan)

_STATIC = Path(__file__).parent / "static"
_INDEX = (_STATIC / "index.html").read_text()
_CLIENTS = (_STATIC / "clients.html").read_text()
_EVENTS = (_STATIC / "events.html").read_text()
_LEASES = (_STATIC / "leases.html").read_text()
_SECURITY = (_STATIC / "security.html").read_text()
_RADIO = (_STATIC / "radio.html").read_text()


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return _INDEX


@app.get("/clients", response_class=HTMLResponse)
async def clients_page() -> str:
    return _CLIENTS


@app.get("/events", response_class=HTMLResponse)
async def events_page() -> str:
    return _EVENTS


@app.get("/leases", response_class=HTMLResponse)
async def leases_page() -> str:
    return _LEASES


@app.get("/api/leases")
async def api_leases() -> JSONResponse:
    return JSONResponse({
        "updated_iso": _state.to_dict()["updated_iso"],
        "leases": _state.leases,
    })


@app.get("/security", response_class=HTMLResponse)
async def security_page() -> str:
    return _SECURITY


@app.get("/api/security")
async def api_security() -> JSONResponse:
    return JSONResponse({
        "updated_iso": _state.to_dict()["updated_iso"],
        "security": _state.security,
    })


@app.get("/api/events")
async def api_events(hours: int = 24) -> JSONResponse:
    hours = max(1, min(hours, 168))
    return JSONResponse({"hours": hours, "events": _events.recent(hours)})


@app.get("/api/state")
async def api_state() -> JSONResponse:
    return JSONResponse(_state.to_dict())


@app.get("/api/clients")
async def api_clients() -> JSONResponse:
    clients = [{**c, "health": _health.metrics(c.get("mac"))} for c in _state.clients]
    return JSONResponse({
        "updated_iso": _state.to_dict()["updated_iso"],
        "clients": clients,
    })


@app.get("/healthz")
async def healthz() -> JSONResponse:
    # Liveness, not last-poll success: healthy while a poll succeeded within the
    # grace window, so a single router hiccup doesn't flap uptime monitors.
    fresh = _last_ok > 0 and (time.time() - _last_ok) < HEALTH_GRACE
    code = 200 if fresh else 503
    return JSONResponse(
        {"ok": _state.ok, "fresh": fresh, "last_ok_age": round(time.time() - _last_ok, 1) if _last_ok else None,
         "error": _state.error},
        status_code=code,
    )


# --------------------------------------------------------------------------
# Phase 2: write actions (DHCP reservations, node reboot).
# Disabled unless ALLOW_WRITES is set. Mutating calls run read-modify-write.
# --------------------------------------------------------------------------
class Reservation(BaseModel):
    mac: str
    ip: str
    description: str


def require_auth(authorization: str | None = Header(default=None)) -> None:
    """If AUTH_TOKEN is set, require HTTP Basic auth (any user, that password)."""
    if not AUTH_TOKEN:
        return
    if authorization and authorization.startswith("Basic "):
        try:
            decoded = base64.b64decode(authorization[6:]).decode()
            if decoded.split(":", 1)[-1] == AUTH_TOKEN:
                return
        except (binascii.Error, ValueError, UnicodeDecodeError):
            pass
    raise HTTPException(401, "authentication required",
                        headers={"WWW-Authenticate": "Basic"})


def _require_writes() -> JNAPClient:
    if not ALLOW_WRITES:
        raise HTTPException(403, "writes disabled (ALLOW_WRITES is off)")
    if _client is None:
        raise HTTPException(503, "client not ready")
    return _client


@app.get("/api/config")
async def api_config() -> dict:
    return {"allow_writes": ALLOW_WRITES, "auth_required": bool(AUTH_TOKEN),
            "router_url": ROUTER_URL}


@app.get("/radio", response_class=HTMLResponse)
async def radio_page() -> str:
    return _RADIO


@app.get("/api/radio")
async def api_radio() -> JSONResponse:
    return JSONResponse({
        "updated_iso": _state.to_dict()["updated_iso"],
        "radio": _state.radio,
    })


@app.get("/api/steering")
async def get_steering() -> dict:
    if _client is None:
        raise HTTPException(503, "client not ready")
    try:
        return await control.get_steering(_client)
    except JNAPError as e:
        raise HTTPException(502, str(e))


class Steering(BaseModel):
    setting: str
    enabled: bool


@app.post("/api/steering")
async def set_steering(s: Steering, _: None = Depends(require_auth)) -> dict:
    client = _require_writes()
    try:
        return await control.set_steering(client, s.setting, s.enabled)
    except control.ValidationError as e:
        raise HTTPException(400, str(e))
    except JNAPError as e:
        raise HTTPException(502, str(e))


@app.get("/api/reservations")
async def get_reservations() -> dict:
    if _client is None:
        raise HTTPException(503, "client not ready")
    try:
        return {"reservations": await control.list_reservations(_client)}
    except JNAPError as e:
        raise HTTPException(502, str(e))


@app.post("/api/reservations")
async def post_reservation(r: Reservation, _: None = Depends(require_auth)) -> dict:
    client = _require_writes()
    try:
        return await control.add_reservation(client, r.mac, r.ip, r.description)
    except control.ValidationError as e:
        raise HTTPException(400, str(e))
    except JNAPError as e:
        raise HTTPException(502, str(e))


@app.delete("/api/reservations/{mac}")
async def del_reservation(mac: str, _: None = Depends(require_auth)) -> dict:
    client = _require_writes()
    try:
        return await control.delete_reservation(client, mac)
    except control.ValidationError as e:
        raise HTTPException(400, str(e))
    except JNAPError as e:
        raise HTTPException(502, str(e))


@app.post("/api/nodes/{ip}/reboot")
async def reboot_node(ip: str, _: None = Depends(require_auth)) -> dict:
    _require_writes()
    try:
        control._check_ip(ip)
        await control.reboot_target(f"http://{ip}", _password())
        return {"ok": True, "rebooting": ip}
    except control.ValidationError as e:
        raise HTTPException(400, str(e))
    except JNAPError as e:
        raise HTTPException(502, str(e))
