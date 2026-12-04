"""Temperature and no-data alerts, kept in the database so everyone sees the same alerts and the
record of each excursion (when, how far, which batches were inside, who did what) is kept.

  warm / cold  opened by a reading outside the safe range, closed by the first reading back inside
  offline      opened by a background check when a sensor fitted to a unit goes quiet,
               closed when it sends again
  sensor_error opened when the node reports the sensor as faulty (status other than NORMAL, no
               values), closed by the next NORMAL reading

Times are when the reading was taken (measured_at), so buffered readings that arrive late are put
where they belong (see rebuild).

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


def _inside_at(conn, device: str, start: datetime, end: datetime | None) -> tuple[list[str], list[str]]:
    """Units the sensor is fitted to, and the batches that were in them at some point between start and end."""
    units = [r["code"] for r in conn.execute("SELECT code FROM containers WHERE device = %s AND active ORDER BY code", (device,))]
    if not units:
        return [], []
    rows = conn.execute(
        """
        SELECT DISTINCT m.batch FROM (
            SELECT batch, container, assigned_at,
                   lead(assigned_at) OVER (PARTITION BY batch ORDER BY assigned_at, id) AS left_at
            FROM assignments
        ) m
        WHERE m.container = ANY(%s) AND m.assigned_at <= coalesce(%s, now()) AND (m.left_at IS NULL OR m.left_at > %s)
        ORDER BY m.batch
        """,
        (units, end, start),
    ).fetchall()
    return units, [r["batch"] for r in rows]


def on_reading(conn, row: dict):
    """Open, update or close this sensor's alerts for a new reading (same transaction as the insert).
    Alerts follow the time the reading was taken (measured_at). A reading older than the newest one of the
    sensor (sent from the node's buffer) changes the past, so the alerts from then on are rebuilt."""
    device, at = row["device"], row["measured_at"]
    # One reading of a sensor at a time, so two quick readings can't both open an alert
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (device,))
    # It is sending again (even a fault report or an old buffered reading means the node is online)
    conn.execute(
        "UPDATE alerts SET ended_at = greatest(%s, started_at) WHERE device = %s AND kind = 'offline' AND ended_at IS NULL",
        (row["received_at"], device),
    )
    newest = conn.execute(
        "SELECT max(measured_at) AS t FROM readings WHERE device = %s AND source = 'sensor' AND id <> %s", (device, row["id"])
    ).fetchone()["t"]
    if newest is not None and at < newest:
        rebuild(conn, device, at)
    else:
        _live(conn, device, row["temperature"], row["status"], at)


def _live(conn, device: str, temperature: float | None, status: str, at: datetime):
    """The newest reading of the sensor: move its alerts forward."""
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


def episodes(readings: list[dict], lsl: float, usl: float) -> list[dict]:
    """Excursions and sensor faults in readings ordered by measured time, as the live path would have
    raised them: [{group, kind, status, start, end (None: still going), last, worst, count}]."""
    out, temp, err = [], None, None
    for r in readings:
        at = r["measured_at"]
        if r["status"] != OK_STATUS:
            if err is None:
                err = {"group": "error", "kind": "sensor_error", "status": r["status"], "start": at, "end": None, "last": None, "worst": None, "count": 0}
                out.append(err)
            err["status"], err["count"] = r["status"], err["count"] + 1
            continue
        if err is not None:
            err["end"], err = at, None
        t = r["temperature"]
        if t is None:
            continue
        kind = "warm" if t > usl else "cold" if t < lsl else None
        if temp is not None and temp["kind"] != kind:
            temp["end"], temp = at, None
        if kind is None:
            continue
        if temp is None:
            temp = {"group": "temp", "kind": kind, "status": None, "start": at, "end": None, "last": t, "worst": t, "count": 0}
            out.append(temp)
        temp["last"], temp["count"] = t, temp["count"] + 1
        temp["worst"] = max(temp["worst"], t) if kind == "warm" else min(temp["worst"], t)
    return out


def rebuild(conn, device: str, at: datetime):
    """A reading from the past arrived: recalculate this sensor's temperature and fault alerts from the
    start of the alert it falls in (or from the reading). Existing alert rows are reused where they overlap,
    so ids and "marked as fixed" records stay; unrecorded alerts that no longer exist are removed."""
    cover = conn.execute(
        """
        SELECT min(started_at) AS t FROM alerts
        WHERE device = %s AND kind <> 'offline' AND started_at <= %s AND (ended_at IS NULL OR ended_at >= %s)
        """,
        (device, at, at),
    ).fetchone()["t"]
    since = min(at, cover) if cover else at
    rows = conn.execute(
        """
        SELECT measured_at, status, temperature FROM readings
        WHERE device = %s AND source = 'sensor' AND measured_at >= %s ORDER BY measured_at, id
        """,
        (device, since),
    ).fetchall()
    r = safe_range(conn)
    found = episodes(rows, r["lsl"], r["usl"])
    old = conn.execute(
        f"SELECT {ALERT_COLS} FROM alerts WHERE device = %s AND kind <> 'offline' AND started_at >= %s ORDER BY started_at, id FOR UPDATE",
        (device, since),
    ).fetchall()
    far = datetime.max.replace(tzinfo=timezone.utc)

    def overlaps(a, e):
        return a["started_at"] <= (e["end"] or far) and e["start"] <= (a["ended_at"] or far)

    def same_group(a, e):
        return a["kind"] in (("sensor_error",) if e["group"] == "error" else ("warm", "cold"))

    used, chosen = set(), {}
    # A recorded fix stays with the excursion that was going on when it was recorded (the latest one that
    # had started by then), even when late readings split the alert it was recorded on
    for a in old:
        if a["handled_at"] is None:
            continue
        options = [i for i, e in enumerate(found) if i not in chosen and same_group(a, e) and overlaps(a, e)]
        started = [i for i in options if found[i]["start"] <= a["handled_at"]]
        if options:
            i = max(started, key=lambda i: found[i]["start"]) if started else min(options, key=lambda i: found[i]["start"])
            chosen[i] = a
            used.add(a["id"])
    # Then every other excursion reuses an overlapping row of the same group, if there is one
    for i, e in enumerate(found):
        if i in chosen:
            continue
        match = [a for a in old if a["id"] not in used and same_group(a, e) and overlaps(a, e)]
        match.sort(key=lambda a: (a["kind"] != e["kind"], a["started_at"]))
        if match:
            chosen[i] = match[0]
            used.add(match[0]["id"])
    plan = [(e, chosen.get(i)) for i, e in enumerate(found)]
    # Alerts with nothing behind them any more: remove, unless someone recorded what was done
    for a in old:
        if a["id"] in used:
            continue
        if a["handled_at"] is None:
            conn.execute("DELETE FROM alerts WHERE id = %s", (a["id"],))
        elif a["ended_at"] is None:
            conn.execute("UPDATE alerts SET ended_at = started_at WHERE id = %s", (a["id"],))
    # Close before opening, so at most one alert of each group is open at any moment
    plan.sort(key=lambda p: p[0]["end"] is None)
    for e, a in plan:
        units, batches = _inside_at(conn, device, e["start"], e["end"])
        values = {
            "kind": e["kind"], "status": e["status"], "start": e["start"], "end": e["end"], "last": e["last"], "worst": e["worst"],
            "n": e["count"], "u": units, "b": batches, "lsl": r["lsl"] if e["group"] == "temp" else None, "usl": r["usl"] if e["group"] == "temp" else None,
        }
        if a:
            conn.execute(
                """
                UPDATE alerts SET kind = %(kind)s, status = %(status)s, started_at = %(start)s, ended_at = %(end)s,
                       last_value = %(last)s, worst_value = %(worst)s, readings = %(n)s,
                       units = ARRAY(SELECT DISTINCT unnest(units || %(u)s::text[]) ORDER BY 1),
                       batches = ARRAY(SELECT DISTINCT unnest(batches || %(b)s::text[]) ORDER BY 1),
                       lsl = coalesce(lsl, %(lsl)s), usl = coalesce(usl, %(usl)s)
                WHERE id = %(id)s
                """,
                {**values, "id": a["id"]},
            )
        else:
            conn.execute(
                """
                INSERT INTO alerts (device, kind, status, started_at, ended_at, lsl, usl, last_value, worst_value, readings, units, batches)
                VALUES (%(d)s, %(kind)s, %(status)s, %(start)s, %(end)s, %(lsl)s, %(usl)s, %(last)s, %(worst)s, %(n)s, %(u)s, %(b)s)
                """,
                {**values, "d": device},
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
