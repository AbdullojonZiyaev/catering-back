import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal

import psycopg
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr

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
    yield


app = FastAPI(title="Catering Sensor API", lifespan=lifespan)

# Browsers may call the API directly only from these origins (comma-separated). Sign-in uses a
# bearer token, not cookies, so another site can't act for a signed-in user.
origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "PATCH"], allow_headers=["Authorization", "Content-Type"]
)
app.include_router(auth.router)
app.include_router(tracking.router)


class Reading(BaseModel):
    # The key may come in the body (current firmware) or in the X-Device-Key header.
    key: SecretStr | None = None
    device: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    # Sensor ranges: SHT-type sensors read -40..125 °C
    temperature: float = Field(ge=-60, le=125, allow_inf_nan=False)
    humidity: float = Field(ge=0, le=100, allow_inf_nan=False)
    source: Literal["sensor", "test"] = "sensor"


# Plain names for the fields in validation messages
FIELD_NAMES = {
    "code": "Code", "name": "Name", "quantity": "Quantity", "quantity_unit": "Unit", "amount": "Amount",
    "supplier": "Supplier", "supplier_lot": "Supplier's lot number", "flight": "Flight", "expires_at": "Use-by",
    "kind": "Type", "device": "Sensor device ID", "username": "Username", "password": "Password", "new": "New password",
    "stage": "Stage", "inputs": "Inputs", "temperature": "Temperature", "humidity": "Humidity", "role": "Role",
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
def save_reading(reading: Reading, x_device_key: str | None = Header(default=None)):
    given = x_device_key or (reading.key.get_secret_value() if reading.key else "")
    if not secrets.compare_digest(given.encode(), API_KEY.encode()):
        raise HTTPException(status_code=401, detail="Invalid device key")

    with connect() as conn:
        row = conn.execute(
            """
            INSERT INTO readings (device, temperature, humidity, source)
            VALUES (%s, %s, %s, %s)
            RETURNING id, device, temperature, humidity, received_at, source
            """,
            (reading.device, reading.temperature, reading.humidity, reading.source),
        ).fetchone()
    return row


@app.get("/api/readings")
def list_readings(
    device: str | None = Query(default=None, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"),
    since: datetime | None = None,
    limit: int = Query(default=200, ge=1, le=5000),
    include_test: bool = False,
):
    """Newest readings first. Filter by device and/or time."""
    where, args = [], []
    if device:
        where.append("device = %s")
        args.append(device)
    if since:
        where.append("received_at > %s")
        args.append(since)
    if not include_test:
        where.append("source = 'sensor'")
    sql = "SELECT id, device, temperature, humidity, source, received_at FROM readings"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY received_at DESC, id DESC LIMIT %s"
    with connect() as conn:
        return conn.execute(sql, (*args, limit)).fetchall()


@app.get("/api/devices")
def list_devices(include_test: bool = False):
    """Every device that has sent data, with its latest reading."""
    filt = "" if include_test else "WHERE source = 'sensor'"
    with connect() as conn:
        return conn.execute(
            f"""
            SELECT DISTINCT ON (device)
                   device, temperature, humidity, received_at AS last_seen,
                   COUNT(*) OVER (PARTITION BY device) AS readings
            FROM readings {filt}
            ORDER BY device, received_at DESC, id DESC
            """
        ).fetchall()
