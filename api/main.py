import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

import psycopg
from fastapi import FastAPI, Header, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator

import alerts
import auth
import tracking
from db import connect, create_schema

API_KEY = os.environ["DEVICE_API_KEY"]


@asynccontextmanager
async def lifespan(app):
    # The database may still be starting; try for about 30 s before giving up.
    for attempt in range(15):
        try:
            create_schema()
            break
        except psycopg.OperationalError:
            if attempt == 14:
                raise
            await asyncio.sleep(2)
    checker = asyncio.create_task(offline_checks())
    yield
    checker.cancel()


async def offline_checks():
    """Every minute: open a no-data alert for fitted sensors that have gone quiet."""
    while True:
        try:
            await asyncio.to_thread(alerts.check_offline)
        except Exception as e:  # e.g. database briefly away: try again next round
            print(f"offline check failed: {e}", flush=True)
        await asyncio.sleep(alerts.CHECK_EVERY_S)


app = FastAPI(title="Catering Sensor API", lifespan=lifespan)

# Browsers may call the API directly only from these origins (comma-separated). Sign-in uses a
# bearer token, not cookies, so another site can't act for a signed-in user.
origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "PATCH", "DELETE"], allow_headers=["Authorization", "Content-Type"]
)
app.include_router(auth.router)
app.include_router(tracking.router)
app.include_router(alerts.router)


class Reading(BaseModel):
    # The key may come in the body (current firmware) or in the X-Device-Key header.
    key: SecretStr | None = None
    device: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    # What the node says about the sensor: NORMAL, or a fault such as SENSOR_ERROR (then no values)
    status: str = Field(default="NORMAL", min_length=1, max_length=40, pattern=r"^[A-Z0-9_]+$")
    # Sensor ranges: SHT-type sensors read -40..125 °C
    temperature: float | None = Field(default=None, ge=-60, le=125, allow_inf_nan=False)
    humidity: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    source: Literal["sensor", "test"] = "sensor"
    # Network and node health (optional)
    rssi: int | None = Field(default=None, ge=-127, le=0)
    seq: int | None = Field(default=None, ge=0, le=2**53)
    uptime_s: int | None = Field(default=None, ge=0, le=20 * 365 * 86400)
    free_heap: int | None = Field(default=None, ge=0, le=2**31 - 1)
    last_send_ms: int | None = Field(default=None, ge=0, le=600_000)
    wifi_reconnects: int | None = Field(default=None, ge=0, le=2**31 - 1)
    reset_reason: str | None = Field(default=None, min_length=1, max_length=40, pattern=r"^[A-Z0-9_]+$")
    # Buffering: when the reading was taken (Unix time, seconds; milliseconds are recognised), whether it
    # comes from the node's buffer, and how many readings are still waiting there
    timestamp: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    queued: bool | None = None
    queue_size: int | None = Field(default=None, ge=0, le=10_000_000)

    def device_time(self) -> datetime | None:
        if self.timestamp is None:
            return None
        ts = self.timestamp / 1000 if self.timestamp > 1e11 else self.timestamp
        try:
            return datetime.fromtimestamp(ts, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    @field_validator("status", "reset_reason", mode="before")
    @classmethod
    def status_upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v

    @model_validator(mode="after")
    def values_when_normal(self):
        if self.status == alerts.OK_STATUS and (self.temperature is None or self.humidity is None):
            raise ValueError("A NORMAL reading needs a temperature and a humidity (send a fault status, e.g. SENSOR_ERROR, when the sensor can't be read)")
        return self


READING_COLS = (
    "id, device, status, temperature, humidity, source, measured_at, received_at, device_time, time_source, queued, queue_size, "
    "rssi, seq, uptime_s, free_heap, last_send_ms, wifi_reconnects, reset_reason"
)
# The node's time is used when it is plausible: not ahead of the server by more than CLOCK_AHEAD,
# and not older than MAX_BACKLOG (a buffer this old, or a clock that was never set, is not trusted)
CLOCK_AHEAD = timedelta(minutes=5)
MAX_BACKLOG = timedelta(days=30)


# Plain names for the fields in validation messages
FIELD_NAMES = {
    "code": "Code", "name": "Name", "quantity": "Quantity", "quantity_unit": "Unit", "amount": "Amount",
    "supplier": "Supplier", "supplier_lot": "Supplier's lot number", "flight": "Flight", "expires_at": "Use-by",
    "kind": "Type", "device": "Sensor device ID", "username": "Username", "password": "Password", "new": "New password",
    "stage": "Stage", "inputs": "Inputs", "temperature": "Temperature", "humidity": "Humidity", "role": "Role",
    "status": "Status", "rssi": "Signal (rssi)", "seq": "Sequence number", "uptime_s": "Uptime", "free_heap": "Free memory",
    "timestamp": "Timestamp", "queued": "Queued", "queue_size": "Queue size", "last_send_ms": "Last send time", "wifi_reconnects": "Wi-Fi reconnects", "reset_reason": "Reset reason", "lsl": "Lower limit", "usl": "Upper limit", "action": "What was done", "note": "Note",
}


def _explain(e: dict) -> str:
    """One validation error in plain words. Never echoes the submitted value (it can be a secret)."""
    loc = [str(x) for x in e.get("loc", ()) if not isinstance(x, int)]
    field = FIELD_NAMES.get(loc[-1], loc[-1]) if loc and loc[-1] != "body" else "The request"
    ctx = {k: (f"{v:g}" if isinstance(v, float) else v) for k, v in (e.get("ctx") or {}).items()}
    t = e.get("type", "")
    if t == "value_error":  # our own checks: the message is already written for people
        return str((e.get("ctx") or {}).get("error") or e.get("msg", "")).removeprefix("Value error, ")
    if t == "greater_than":
        return f"{field} must be more than {ctx.get('gt')}"
    if t == "greater_than_equal":
        return f"{field} must be at least {ctx.get('ge')}"
    if t in ("less_than_equal", "less_than"):
        return f"{field} is too large (at most {ctx.get('le', ctx.get('lt'))})"
    if t == "string_too_short":
        return f"{field} can't be empty" if ctx.get("min_length") == 1 else f"{field} needs at least {ctx.get('min_length')} characters"
    if t == "string_too_long":
        return f"{field} is too long (at most {ctx.get('max_length')} characters)"
    if t == "too_long":
        return f"Too many {field.lower()} (at most {ctx.get('max_length')})"
    if t == "string_pattern_mismatch":
        return f"{field} has characters that are not allowed"
    if t == "literal_error":
        return f"{field} must be one of {ctx.get('expected')}"
    if t == "missing":
        return f"{field} is missing"
    if t.startswith(("float", "int", "finite")):
        return f"{field} must be a number"
    if t.startswith("datetime"):
        return f"{field} must be a date and time"
    return f"{field} is not valid"


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    # Do not return the submitted payload: it can contain a secret (device key, password).
    errors = exc.errors()
    fields = sorted({str(e["loc"][-1]) for e in errors if e.get("loc")} - {"key", "password", "current", "new"})
    return JSONResponse(
        status_code=422,
        content={"detail": ". ".join(dict.fromkeys(_explain(e) for e in errors)) or "Invalid request", "fields": fields},
    )


@app.get("/health")
def health():
    try:
        with connect() as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:
        return JSONResponse(status_code=503, content={"status": "error", "database": "unreachable"})
    return {"status": "ok", "database": "connected"}


@app.post("/api/readings", status_code=201)
def save_reading(reading: Reading, response: Response, x_device_key: str | None = Header(default=None)):
    """201: stored. 200 with "duplicate": true: this reading (same device, timestamp and seq) was stored
    already, e.g. a buffered reading sent again; the node can drop it from its buffer either way."""
    given = x_device_key or (reading.key.get_secret_value() if reading.key else "")
    if not secrets.compare_digest(given.encode(), API_KEY.encode()):
        raise HTTPException(status_code=401, detail="Invalid device key")

    now = datetime.now(timezone.utc)
    sent = reading.device_time()
    trusted = sent is not None and now - MAX_BACKLOG <= sent <= now + CLOCK_AHEAD
    with connect() as conn:
        row = conn.execute(
            f"""
            INSERT INTO readings (device, status, temperature, humidity, source, measured_at, device_time, time_source,
                                  queued, queue_size, rssi, seq, uptime_s, free_heap, last_send_ms, wifi_reconnects, reset_reason)
            VALUES (%s, %s, %s, %s, %s, coalesce(%s, now()), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (device, device_time, (coalesce(seq, -1))) WHERE device_time IS NOT NULL DO NOTHING
            RETURNING {READING_COLS}
            """,
            (reading.device, reading.status, reading.temperature, reading.humidity, reading.source, sent if trusted else None, sent,
             "device" if trusted else "server", reading.queued, reading.queue_size, reading.rssi, reading.seq, reading.uptime_s,
             reading.free_heap, reading.last_send_ms, reading.wifi_reconnects, reading.reset_reason),
        ).fetchone()
        if row is None:
            response.status_code = 200
            dup = conn.execute(
                f"SELECT {READING_COLS} FROM readings WHERE device = %s AND device_time = %s AND coalesce(seq, -1) = coalesce(%s, -1)",
                (reading.device, sent, reading.seq),
            ).fetchone()
            return {**dup, "duplicate": True}
        if reading.source == "sensor":
            alerts.on_reading(conn, row)
    return row


@app.get("/api/readings")
def list_readings(
    device: str | None = Query(default=None, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"),
    since: datetime | None = None,
    limit: int = Query(default=200, ge=1, le=5000),
    include_test: bool = False,
):
    """Newest first by the time they were taken (measured_at). Filter by device and/or time (measured_at)."""
    where, args = [], []
    if device:
        where.append("device = %s")
        args.append(device)
    if since:
        where.append("measured_at > %s")
        args.append(since)
    if not include_test:
        where.append("source = 'sensor'")
    sql = f"SELECT {READING_COLS} FROM readings"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY measured_at DESC, id DESC LIMIT %s"
    with connect() as conn:
        return conn.execute(sql, (*args, limit)).fetchall()


@app.get("/api/devices")
def list_devices(include_test: bool = False):
    """Every device that has sent data, with its latest reading by measured time (status, values,
    measured_at), when it was last heard from (last_seen: newest received_at, also for buffered readings),
    and its last good temperature (last_ok_temperature, last_ok_at), so a faulty sensor still shows a value."""
    filt = "" if include_test else "WHERE source = 'sensor'"
    ok = "" if include_test else "AND o.source = 'sensor'"
    with connect() as conn:
        return conn.execute(
            f"""
            SELECT DISTINCT ON (device)
                   device, status, temperature, humidity, measured_at, time_source,
                   max(received_at) OVER (PARTITION BY device) AS last_seen,
                   rssi, seq, uptime_s, free_heap, last_send_ms, wifi_reconnects, reset_reason,
                   COUNT(*) OVER (PARTITION BY device) AS readings,
                   (SELECT o.temperature FROM readings o WHERE o.device = r.device AND o.temperature IS NOT NULL {ok}
                     ORDER BY o.measured_at DESC, o.id DESC LIMIT 1) AS last_ok_temperature,
                   (SELECT max(o.measured_at) FROM readings o WHERE o.device = r.device AND o.temperature IS NOT NULL {ok}) AS last_ok_at
            FROM readings r {filt}
            ORDER BY device, measured_at DESC, id DESC
            """
        ).fetchall()
