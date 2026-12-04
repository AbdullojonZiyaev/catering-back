"""Temperature and no-data alerts, kept in the database so everyone sees the same alerts and the
record of each excursion (when, how far, which batches were inside, who did what) is kept.

  warm / cold  opened by a reading outside the safe range, closed by the first reading back inside
  offline      opened by a background check when a sensor fitted to a unit goes quiet,
               closed when it sends again
  sensor_error opened when the node reports the sensor as faulty (status other than NORMAL, no
               values), closed by the next NORMAL reading

Only real sensor readings count (source "sensor"); test readings never raise alerts.
"""

import statistics
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator

from psycopg.types.json import Jsonb

from auth import admin_user, current_user
from db import connect

router = APIRouter(prefix="/api")

DEFAULT_RANGE = {"lsl": 20.0, "usl": 25.0}
OFFLINE_MIN = timedelta(minutes=5)  # quiet for at least this long ...
OFFLINE_INTERVALS = 5  # ... and this many usual intervals between readings
OFFLINE_MAX = timedelta(days=7)  # quieter than this: a sensor no longer in use, no new alert
CHECK_EVERY_S = 60

ALERT_COLS = """id, device, kind, status, started_at, ended_at, lsl, usl, last_value, worst_value, readings,
                units, batches, handled_at, handled_by, action, note"""
OK_STATUS = "NORMAL"
# Must match the unique index alerts_one_open_each (db.py)
ONE_OPEN = "(device, (CASE WHEN kind IN ('warm', 'cold') THEN 'temp' ELSE kind END)) WHERE ended_at IS NULL"


def safe_range(conn) -> dict:
    row = conn.execute("SELECT value, updated_at, updated_by FROM settings WHERE key = 'safe_range'").fetchone()
    value = row["value"] if row else DEFAULT_RANGE
    return {"lsl": float(value["lsl"]), "usl": float(value["usl"]), "updated_at": row and row["updated_at"], "updated_by": row and row["updated_by"]}


def _inside(conn, device: str) -> tuple[list[str], list[str]]:
    """Units in service the sensor is fitted to, and the open batches in them now."""
    units = [r["code"] for r in conn.execute("SELECT code FROM containers WHERE device = %s AND active ORDER BY code", (device,))]
    if not units:
        return [], []
    batches = conn.execute(
        """
        SELECT a.batch FROM (
            SELECT DISTINCT ON (batch) batch, container FROM assignments ORDER BY batch, assigned_at DESC, id DESC
        ) a JOIN batches b ON b.code = a.batch
        WHERE a.container = ANY(%s) AND b.active
        ORDER BY a.batch
        """,
        (units,),
    ).fetchall()
    return units, [r["batch"] for r in batches]


def on_reading(conn, device: str, temperature: float | None, status: str, at: datetime):
    """Open, update or close this sensor's alerts for a new reading (same transaction as the insert)."""
    # One reading of a sensor at a time, so two quick readings can't both open an alert
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (device,))
    # It is sending again (even a fault report means the node is online)
    conn.execute("UPDATE alerts SET ended_at = %s WHERE device = %s AND kind = 'offline' AND ended_at IS NULL", (at, device))

    if status != OK_STATUS:
        # Faulty sensor: its values (if any) can't be trusted. The temperature alert stays as it was.
        units, batches = _inside(conn, device)
        conn.execute(
            f"""
            INSERT INTO alerts (device, kind, status, started_at, readings, units, batches) VALUES (%(d)s, 'sensor_error', %(s)s, %(at)s, 1, %(u)s, %(b)s)
            ON CONFLICT {ONE_OPEN} DO UPDATE SET
                status = excluded.status, readings = alerts.readings + 1,
                units = ARRAY(SELECT DISTINCT unnest(alerts.units || excluded.units) ORDER BY 1),
                batches = ARRAY(SELECT DISTINCT unnest(alerts.batches || excluded.batches) ORDER BY 1)
            """,
            {"d": device, "s": status, "at": at, "u": units, "b": batches},
        )
        return
    conn.execute("UPDATE alerts SET ended_at = greatest(%s, started_at) WHERE device = %s AND kind = 'sensor_error' AND ended_at IS NULL", (at, device))
    if temperature is None:
        return

    r = safe_range(conn)
    kind = "warm" if temperature > r["usl"] else "cold" if temperature < r["lsl"] else None
    current = conn.execute(
        "SELECT id, kind FROM alerts WHERE device = %s AND kind IN ('warm', 'cold') AND ended_at IS NULL FOR UPDATE", (device,)
    ).fetchone()
    if current and current["kind"] != kind:
        # Back inside (or straight from too warm to too cold): this excursion is over
        conn.execute("UPDATE alerts SET ended_at = greatest(%s, started_at) WHERE id = %s", (at, current["id"]))
        current = None
    if not kind:
        return
    units, batches = _inside(conn, device)
    if current:
        conn.execute(
            """
            UPDATE alerts SET last_value = %(t)s, readings = readings + 1,
                   worst_value = CASE WHEN kind = 'warm' THEN greatest(worst_value, %(t)s) ELSE least(worst_value, %(t)s) END,
                   units = ARRAY(SELECT DISTINCT unnest(units || %(u)s::text[]) ORDER BY 1),
                   batches = ARRAY(SELECT DISTINCT unnest(batches || %(b)s::text[]) ORDER BY 1)
            WHERE id = %(id)s
            """,
            {"t": temperature, "u": units, "b": batches, "id": current["id"]},
        )
    else:
        conn.execute(
            """
            INSERT INTO alerts (device, kind, started_at, lsl, usl, last_value, worst_value, readings, units, batches)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, %s)
            """,
            (device, kind, at, r["lsl"], r["usl"], temperature, temperature, units, batches),
        )


def check_offline(now: datetime | None = None):
    """Open a no-data alert for every fitted sensor that has gone quiet; close those no longer fitted."""
    now = now or datetime.now(timezone.utc)
    with connect() as conn:
        conn.execute(
            """
            UPDATE alerts SET ended_at = greatest(%s, started_at)
            WHERE kind = 'offline' AND ended_at IS NULL
              AND device NOT IN (SELECT device FROM containers WHERE active AND device IS NOT NULL)
            """,
            (now,),
        )
        devices = [r["device"] for r in conn.execute("SELECT DISTINCT device FROM containers WHERE active AND device IS NOT NULL")]
        for device in devices:
            times = [
                r["received_at"]
                for r in conn.execute(
                    "SELECT received_at FROM readings WHERE device = %s AND source = 'sensor' ORDER BY received_at DESC LIMIT 50", (device,)
                )
            ]
            if not times:
                continue
            last = times[0]
            gaps = [(a - b).total_seconds() for a, b in zip(times, times[1:])]
            usual = statistics.median(gaps) if len(gaps) >= 2 else 60
            if not (max(OFFLINE_MIN, timedelta(seconds=usual * OFFLINE_INTERVALS)) < now - last < OFFLINE_MAX):
                continue
            units, batches = _inside(conn, device)
            conn.execute(
                """
                INSERT INTO alerts (device, kind, started_at, units, batches) VALUES (%s, 'offline', %s, %s, %s)
                ON CONFLICT {ONE_OPEN} DO NOTHING
                """.format(ONE_OPEN=ONE_OPEN),
                (device, last, units, batches),
            )


# ---------------- API ----------------


@router.get("/alerts")
def list_alerts(
    status: Literal["open", "closed", "all"] = "all",
    since: datetime | None = None,
    device: str | None = Query(default=None, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"),
    limit: int = Query(default=200, ge=1, le=2000),
):
    """Newest first. "since" keeps the alerts still open or ended after that time."""
    where, args = [], []
    if status == "open":
        where.append("ended_at IS NULL")
    elif status == "closed":
        where.append("ended_at IS NOT NULL")
    if since:
        where.append("(ended_at IS NULL OR ended_at > %s)")
        args.append(since)
    if device:
        where.append("device = %s")
        args.append(device)
    sql = f"SELECT {ALERT_COLS} FROM alerts"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY started_at DESC, id DESC LIMIT %s"
    with connect() as conn:
        return conn.execute(sql, (*args, limit)).fetchall()


def _alert(conn, alert_id: int) -> dict:
    row = conn.execute(f"SELECT {ALERT_COLS}, handled_user FROM alerts WHERE id = %s FOR UPDATE", (alert_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No such alert")
    return row


def _strip(v):
    return v.strip() if isinstance(v, str) else v


class Handling(BaseModel):
    action: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)

    _clean = field_validator("action", "note", mode="before")(_strip)

    @field_validator("note")
    @classmethod
    def empty_note(cls, v):
        return v or None


@router.post("/alerts/{alert_id}/handled")
def mark_handled(alert_id: int, body: Handling, user: dict = Depends(current_user)):
    """Record what was done about an alert (also after it has ended)."""
    with connect() as conn:
        a = _alert(conn, alert_id)
        if a["handled_at"]:
            raise HTTPException(status_code=409, detail=f"Already marked as fixed by {a['handled_by']}")
        return conn.execute(
            f"""
            UPDATE alerts SET handled_at = now(), handled_by = %s, handled_user = %s, action = %s, note = %s
            WHERE id = %s RETURNING {ALERT_COLS}
            """,
            (user["name"], user["id"], body.action, body.note, alert_id),
        ).fetchone()


@router.delete("/alerts/{alert_id}/handled")
def undo_handled(alert_id: int, user: dict = Depends(current_user)):
    """Take back "marked as fixed": the person who did it, or an admin."""
    with connect() as conn:
        a = _alert(conn, alert_id)
        if not a["handled_at"]:
            raise HTTPException(status_code=409, detail="It isn't marked as fixed")
        if a["handled_user"] != user["id"] and user["role"] != "admin":
            raise HTTPException(status_code=403, detail=f"Only the person who marked it ({a['handled_by']}) or an admin can undo this")
        return conn.execute(
            f"UPDATE alerts SET handled_at = NULL, handled_by = NULL, handled_user = NULL, action = NULL, note = NULL WHERE id = %s RETURNING {ALERT_COLS}",
            (alert_id,),
        ).fetchone()


class SafeRange(BaseModel):
    lsl: float = Field(ge=-60, le=125, allow_inf_nan=False)
    usl: float = Field(ge=-60, le=125, allow_inf_nan=False)

    @model_validator(mode="after")
    def ordered(self):
        if self.usl - self.lsl < 0.5:
            raise ValueError("The upper limit must be at least 0.5 °C above the lower limit")
        return self


@router.get("/settings/safe-range")
def get_safe_range():
    with connect() as conn:
        return safe_range(conn)


@router.patch("/settings/safe-range")
def set_safe_range(body: SafeRange, user: dict = Depends(admin_user)):
    """Applies from the next reading: an open alert ends at the first reading inside the new range."""
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at, updated_by) VALUES ('safe_range', %s, now(), %s)
            ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = now(), updated_by = excluded.updated_by
            """,
            (Jsonb({"lsl": body.lsl, "usl": body.usl}), user["name"]),
        )
        return safe_range(conn)
