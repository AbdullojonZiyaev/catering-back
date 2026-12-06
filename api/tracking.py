"""Batch tracking: ingredient lots, production batches and meal batches, what each was made from,
and which truck, trolley, fridge or cold room each one is in.

Data loggers sign in on the dashboard's scan page. They register batches (scanning the labels of
what each was made from) and scan a batch label, then a unit label, to move it.
Each scan is a row in "assignments"; a batch is wherever its newest row says.
Reads are open (the operator dashboard has no sign-in); changes need a signed-in user.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator

from auth import admin_user, current_user
from db import connect

router = APIRouter(prefix="/api")

CODE = r"^[A-Z0-9][A-Z0-9_-]{0,39}$"  # what goes in the QR code; stored upper-case
Kind = Literal["truck", "trolley", "fridge", "cold_room", "other"]


def _upper(v):
    return v.strip().upper() if isinstance(v, str) else v


def _strip(v):
    """Trim text; blank optional text counts as not given."""
    if isinstance(v, str):
        v = " ".join(v.split())
    return v


def _flight(v):
    # "ek 202" -> "EK202"
    return "".join(v.split()).upper() if isinstance(v, str) else v


def _clean_code(code: str) -> str:
    code = code.strip().upper()
    if not re.match(CODE, code):
        raise HTTPException(status_code=404, detail="Unknown code")
    return code


# ---- units (containers) ----

class NewContainer(BaseModel):
    code: str = Field(pattern=CODE)
    name: str = Field(min_length=1, max_length=80)
    kind: Kind
    device: str | None = Field(default=None, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")

    _up = field_validator("code", mode="before")(_upper)
    _st = field_validator("name", "device", mode="before")(_strip)


class ContainerChange(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    kind: Kind | None = None
    device: str | None = Field(default=None, max_length=100, pattern=r"^[A-Za-z0-9_-]*$")  # "" removes the sensor
    active: bool | None = None

    _st = field_validator("name", "device", mode="before")(_strip)


CONTAINER_COLS = "code, name, kind, device, active, created_at, closed_at, closed_by"


@router.get("/containers")
def list_containers(include_inactive: bool = False):
    where = "" if include_inactive else "WHERE active"
    with connect() as conn:
        return conn.execute(f"SELECT {CONTAINER_COLS} FROM containers {where} ORDER BY kind, name").fetchall()


@router.post("/containers", status_code=201)
def create_container(body: NewContainer, _: dict = Depends(admin_user)):
    with connect() as conn:
        row = conn.execute(
            f"INSERT INTO containers (code, name, kind, device) VALUES (%s, %s, %s, %s) ON CONFLICT (code) DO NOTHING RETURNING {CONTAINER_COLS}",
            (body.code, body.name.strip(), body.kind, body.device or None),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=409, detail="A unit with that code exists already")
    return row


@router.patch("/containers/{code}")
def update_container(code: str, body: ContainerChange, user: dict = Depends(admin_user)):
    changes = body.model_dump(exclude_unset=True)
    _closing(changes, user)
    if "device" in changes:
        changes["device"] = changes["device"] or None
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    if not changes:
        raise HTTPException(status_code=400, detail="Nothing to change")
    sets = ", ".join(f"{k} = %s" for k in changes)  # keys come from the model, not the client
    with connect() as conn:
        row = conn.execute(f"UPDATE containers SET {sets} WHERE code = %s RETURNING {CONTAINER_COLS}", (*changes.values(), _clean_code(code))).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No such unit")
    return row


def _closing(changes: dict, user: dict):
    """Closing (active false) records when and by whom; reopening clears it."""
    if "active" in changes:
        changes["closed_at"] = None if changes["active"] else datetime.now(timezone.utc)
        changes["closed_by"] = None if changes["active"] else user["name"]


@router.delete("/containers/{code}", status_code=204)
def delete_container(code: str, _: dict = Depends(admin_user)):
    """Remove a unit added by mistake. Only a unit nothing was ever scanned into: otherwise the
    batches' histories would lose it, so take it out of service instead."""
    code = _clean_code(code)
    with connect() as conn:
        if not conn.execute("SELECT 1 FROM containers WHERE code = %s FOR UPDATE", (code,)).fetchone():
            raise HTTPException(status_code=404, detail="No such unit")
        n = conn.execute("SELECT count(*) AS n FROM assignments WHERE container = %s", (code,)).fetchone()["n"]
        if n:
            raise HTTPException(
                status_code=409,
                detail=f"{code} can't be deleted: batches were scanned into it {n} time{'s' if n != 1 else ''}, and their histories need it. Take it out of service instead.",
            )
        conn.execute("DELETE FROM containers WHERE code = %s", (code,))


# ---- batches: ingredient lots, production batches, meal batches ----

Stage = Literal["ingredient", "production", "meal"]
# What each stage is made from
INPUT_STAGE = {"production": "ingredient", "meal": "production"}
STAGE_NAME = {"ingredient": "an ingredient lot", "production": "a production batch", "meal": "a meal batch"}
STAGE_PLURAL = {"ingredient": "ingredient lots", "production": "production batches"}
# What a quantity of each stage can be counted in; counted units take whole numbers only
STAGE_UNITS = {"ingredient": ("kg", "L", "pcs"), "production": ("kg", "L", "portions"), "meal": ("meals",)}
WHOLE_UNITS = {"pcs", "portions", "meals"}
FLIGHT = r"^[A-Z0-9]{2}[0-9]{1,4}[A-Z]?$"  # EK202, FZ1234, 6E21
MAX_QTY = 1e6
MAX_SHELF = timedelta(days=3650)


def _fmt(x: float) -> str:
    return f"{x:g}"


# ---- allergens, diet and halal ----
# Recorded on ingredient lots when they are received; production and meal batches get them from the
# lots they were made from (through batch_inputs), so nobody types them twice.
#   contains     allergens and diet tags in the lot (from its label / specification)
#   may_contain  allergens it may carry as traces (cross-contact at the supplier)
#   halal        true: halal certificate seen, false: not halal, null: not recorded
# The dashboard has the same lists (dashboard/src/lib/diet.js).
ALLERGENS = {  # the 14 major allergens (covers the UAE GSO 9 list)
    "gluten": "Gluten (wheat, rye, barley, oats)",
    "crustaceans": "Crustaceans",
    "molluscs": "Molluscs",
    "egg": "Egg",
    "fish": "Fish",
    "peanuts": "Peanuts",
    "tree_nuts": "Tree nuts",
    "soy": "Soy",
    "milk": "Milk",
    "sesame": "Sesame",
    "mustard": "Mustard",
    "celery": "Celery",
    "lupin": "Lupin",
    "sulphites": "Sulphites",
}
DIET_TAGS = {  # what the airline's special meals rule out, besides allergens
    "beef": "Beef or veal",
    "meat": "Other meat (lamb, goat, ...)",
    "poultry": "Poultry",
    "raw_fish": "Raw or smoked fish",
    "gelatine": "Animal gelatine",
    "animal_fat": "Animal fat or rennet",
    "honey": "Honey",
    "root_veg": "Root vegetables (onion, garlic, ginger, potato, carrot, mushroom, radish, turmeric)",
}
TAGS = ALLERGENS | DIET_TAGS
_ANIMAL = {"beef", "meat", "poultry", "fish", "crustaceans", "molluscs", "gelatine", "animal_fat"}
_VEGAN = _ANIMAL | {"egg", "milk", "honey"}
# Special meal codes (IATA, as on the Emirates dietary page) and what each must NOT contain.
# An empty set: no ingredient rule (the recipe decides, e.g. low salt), so nothing to check here.
MEAL_CODES = {
    "AVML": ("Indian vegetarian", _ANIMAL | {"egg"}),
    "VJML": ("Vegetarian Jain", _VEGAN | {"root_veg"}),
    "HNML": ("Non-vegetarian Hindu", {"beef", "raw_fish"}),
    "KSML": ("Kosher", set()),
    "VGML": ("Vegan", _VEGAN),
    "GFML": ("Gluten friendly", {"gluten"}),
    "NLML": ("Low lactose", {"milk"}),
    "BBML": ("Baby", {"gluten", "egg", "fish", "crustaceans", "molluscs"}),
    "BLML": ("Bland", set()),
    "DBML": ("Diabetic", set()),
    "LFML": ("Low fat", set()),
    "LSML": ("Low salt", set()),
    "CHML": ("Child", set()),
}
MEAL_CODE = r"^(" + "|".join(MEAL_CODES) + r")$"
LOADING_KINDS = {"truck", "trolley"}  # units that take food to the aircraft


def _tags(allowed: dict):
    """Validator: a list of known tags, cleaned (lower case, no repeats, in a fixed order)."""

    def check(v):
        if v is None:
            return v
        if not isinstance(v, list):
            raise ValueError("Give a list of tags")
        out = set()
        for t in v:
            t = t.strip().lower() if isinstance(t, str) else t
            if t not in allowed:
                raise ValueError(f"Unknown tag {t!r}. Use: {', '.join(allowed)}")
            out.add(t)
        return [t for t in allowed if t in out]

    return check


def _names(tags) -> str:
    return ", ".join(TAGS[t].split(" (")[0].lower() for t in tags)


def with_diet(row: dict | None) -> dict | None:
    """Add what a batch contains (from its lots), its halal status and any problem with its meal code.

    Needs the "lots" and "not_linked" columns of BATCHES_SQL. Adds:
      contains_all, may_contain_all   tags of all the ingredient lots it was made from
      halal_status                    "yes" (every lot certified), "no" (a lot is not halal), "unknown"
      problems  [{kind, text, codes}] why it can't be loaded (kind "diet", "halal" or "unchecked")
      warnings  [text]                worth knowing, nothing blocked
    """
    if row is None:
        return row
    lots = row.pop("lots", None) or []
    not_linked = row.pop("not_linked", None) or []
    contains = {t for lot in lots for t in lot["contains"] or []}
    may = {t for lot in lots for t in lot["may_contain"] or []} - contains
    row["contains_all"] = [t for t in TAGS if t in contains]
    row["may_contain_all"] = [t for t in ALLERGENS if t in may]
    bad = [lot["code"] for lot in lots if lot["halal"] is False]
    unknown = [lot["code"] for lot in lots if lot["halal"] is None]
    row["halal_status"] = "no" if bad else "unknown" if unknown or not lots else "yes"

    problems, warnings = [], []
    if bad:
        what = "is" if row["stage"] == "ingredient" else f"is made with {', '.join(bad)}, which {'is' if len(bad) == 1 else 'are'}"
        problems.append({"kind": "halal", "codes": bad, "text": f"Not halal: {row['code']} {what} not halal certified, and all meals must be halal"})
    elif unknown and row["stage"] != "ingredient":
        warnings.append(f"Halal certificate not recorded for {', '.join(unknown)}")
    code = row.get("meal_code") if row["stage"] == "meal" else None
    if code:
        name, banned = MEAL_CODES[code]
        for tag in [t for t in TAGS if t in banned & contains]:
            src = [lot["code"] for lot in lots if tag in (lot["contains"] or [])]
            problems.append({"kind": "diet", "codes": src, "text": f"{code} ({name.lower()}) must not contain {_names([tag])}: it comes from {', '.join(src)}"})
        if banned and not_linked:
            problems.append({
                "kind": "unchecked",
                "codes": not_linked,
                "text": f"{code} can't be checked: nothing is linked to {', '.join(not_linked)}, so its ingredients are unknown",
            })
        traces = [t for t in ALLERGENS if t in banned & may]
        if traces:
            warnings.append(f"May contain traces of {_names(traces)} ({code})")
    row["problems"] = problems
    row["warnings"] = warnings
    return row


def _hard(row: dict) -> list[str]:
    """Problems that stop a registration or a change outright (not the "can't check yet" ones)."""
    return [p["text"] for p in row["problems"] if p["kind"] != "unchecked"]


def _check_quantity(quantity, unit, stage):
    if quantity is None:
        return
    if not unit:
        raise ValueError("Give the unit of the quantity (kg, L, ...)")
    if unit not in STAGE_UNITS[stage]:
        raise ValueError(f"{STAGE_NAME[stage].capitalize()} is counted in {', '.join(STAGE_UNITS[stage])}, not {unit}")
    if unit in WHOLE_UNITS and quantity != int(quantity):
        raise ValueError(f"Quantity in {unit} must be a whole number")


class Input(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    amount: float | None = Field(default=None, gt=0, le=MAX_QTY, allow_inf_nan=False)  # in the input's quantity_unit

    _up = field_validator("code", mode="before")(_upper)


class NewBatch(BaseModel):
    code: str = Field(pattern=CODE)
    stage: Stage = "meal"
    name: str = Field(min_length=1, max_length=120)
    quantity: float | None = Field(default=None, gt=0, le=MAX_QTY, allow_inf_nan=False)
    quantity_unit: str | None = Field(default=None, max_length=12)
    supplier: str | None = Field(default=None, max_length=120)
    supplier_lot: str | None = Field(default=None, max_length=60)
    flight: str | None = Field(default=None, max_length=20)
    expires_at: datetime | None = None
    contains: list[str] = []  # ingredient lots only: allergens and diet tags (TAGS)
    may_contain: list[str] = []  # ingredient lots only: allergens as traces (ALLERGENS)
    halal: bool | None = None  # ingredient lots only: halal certificate seen
    meal_code: str | None = Field(default=None, pattern=MEAL_CODE)  # meal batches only: special meal, e.g. GFML
    inputs: list[Input] = Field(default=[], max_length=50)

    _up = field_validator("code", "meal_code", mode="before")(_upper)
    _fl = field_validator("flight", mode="before")(_flight)
    _st = field_validator("name", "quantity_unit", "supplier", "supplier_lot", mode="before")(_strip)
    _ct = field_validator("contains", mode="before")(_tags(TAGS))
    _mc = field_validator("may_contain", mode="before")(_tags(ALLERGENS))

    @model_validator(mode="after")
    def _check(self):
        _check_quantity(self.quantity, self.quantity_unit, self.stage)
        if self.quantity is None:
            self.quantity_unit = None
        # Fields that belong to another stage are dropped
        if self.stage != "ingredient":
            self.supplier = self.supplier_lot = self.halal = None
            self.contains, self.may_contain = [], []
        if self.stage != "meal":
            self.flight = self.meal_code = None
        if self.flight and not re.match(FLIGHT, self.flight):
            raise ValueError("Flight should look like EK202: the airline code, then the flight number")
        if self.expires_at:
            at = self.expires_at if self.expires_at.tzinfo else self.expires_at.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if at < now - timedelta(minutes=5):
                raise ValueError("The use-by is in the past: food past its use-by can't be registered")
            if at > now + MAX_SHELF:
                raise ValueError("The use-by is more than 10 years away: check the date")
        return self


class BatchChange(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    quantity: float | None = Field(default=None, gt=0, le=MAX_QTY, allow_inf_nan=False)
    quantity_unit: str | None = Field(default=None, max_length=12)
    supplier: str | None = Field(default=None, max_length=120)
    supplier_lot: str | None = Field(default=None, max_length=60)
    flight: str | None = Field(default=None, max_length=20, pattern=FLIGHT)
    expires_at: datetime | None = None
    contains: list[str] | None = None
    may_contain: list[str] | None = None
    halal: bool | None = None  # sent as null: "not recorded"
    meal_code: str | None = Field(default=None, pattern=MEAL_CODE)  # sent as null: no special meal
    active: bool | None = None

    _up = field_validator("meal_code", mode="before")(lambda v: _upper(v) or None)
    _fl = field_validator("flight", mode="before")(_flight)
    _st = field_validator("name", "quantity_unit", "supplier", "supplier_lot", mode="before")(_strip)
    _ct = field_validator("contains", mode="before")(_tags(TAGS))
    _mc = field_validator("may_contain", mode="before")(_tags(ALLERGENS))


class NewInputs(BaseModel):
    inputs: list[Input] = Field(min_length=1, max_length=50)


# Each batch with where it is now (newest assignment), who put it there,
# what it was made from (inputs) and what it went into (used_in)
BATCHES_SQL = """
SELECT b.code, b.stage, b.name, b.quantity, b.quantity_unit, b.supplier, b.supplier_lot, b.flight,
       b.expires_at, b.active, b.created_at, b.closed_at, b.closed_by, b.dispatched_at, b.dispatched_by,
       a.container, a.assigned_at, u.name AS assigned_by,
       COALESCE((SELECT json_agg(json_build_object('code', i.input, 'amount', i.amount) ORDER BY i.created_at, i.input)
                 FROM batch_inputs i WHERE i.batch = b.code), '[]') AS inputs,
       COALESCE((SELECT json_agg(o.batch ORDER BY o.created_at, o.batch)
                 FROM batch_inputs o WHERE o.input = b.code), '[]') AS used_in,
       (SELECT sum(o.amount) FROM batch_inputs o WHERE o.input = b.code) AS used_amount,
       b.contains, b.may_contain, b.halal, b.meal_code, up.lots, up.not_linked
FROM batches b
LEFT JOIN LATERAL (
    SELECT container, assigned_at, user_id FROM assignments
    WHERE batch = b.code ORDER BY assigned_at DESC, id DESC LIMIT 1
) a ON true
LEFT JOIN users u ON u.id = a.user_id
LEFT JOIN LATERAL (
    -- Everything it was made from, all the way back: its ingredient lots (with what they contain)
    -- and any production or meal batch with nothing linked (so its ingredients are unknown)
    WITH RECURSIVE back(code) AS (
        SELECT b.code
        UNION
        SELECT i.input FROM batch_inputs i JOIN back ON i.batch = back.code
    )
    SELECT COALESCE(json_agg(json_build_object('code', x.code, 'contains', x.contains, 'may_contain', x.may_contain, 'halal', x.halal)
                             ORDER BY x.code) FILTER (WHERE x.stage = 'ingredient'), '[]') AS lots,
           COALESCE(array_agg(x.code ORDER BY x.code) FILTER (
               WHERE x.stage <> 'ingredient' AND NOT EXISTS (SELECT 1 FROM batch_inputs n WHERE n.batch = x.code)), '{}') AS not_linked
    FROM back JOIN batches x ON x.code = back.code
) up ON true
"""


def _blank(v):
    v = v.strip() if isinstance(v, str) else v
    return v or None


@router.get("/batches")
def list_batches(
    include_inactive: bool = False,
    container: str | None = Query(default=None, max_length=40),
    stage: Stage | None = None,
):
    where, args = [], []
    if not include_inactive:
        where.append("b.active")
    if container:
        where.append("a.container = %s")
        args.append(container.strip().upper())
    if stage:
        where.append("b.stage = %s")
        args.append(stage)
    sql = BATCHES_SQL + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY b.created_at DESC"
    with connect() as conn:
        return [with_diet(r) for r in conn.execute(sql, args).fetchall()]


def _batch(conn, code: str) -> dict | None:
    return with_diet(conn.execute(BATCHES_SQL + " WHERE b.code = %s", (code,)).fetchone())


def _refuse_new_problems(row: dict, before: list[str] = ()):
    """Undo the change (422, the transaction rolls back) when it made a batch break its rules:
    a non-halal lot, or a special meal with what its code rules out."""
    new = [t for t in _hard(row) if t not in before]
    if new:
        raise HTTPException(status_code=422, detail=" · ".join(new))


def _affected(conn, code: str) -> list[dict]:
    """The batches made from this one (all the way forward) that now have a problem."""
    rows = conn.execute(
        """
        WITH RECURSIVE fwd(code) AS (
            SELECT batch FROM batch_inputs WHERE input = %s
            UNION
            SELECT i.batch FROM batch_inputs i JOIN fwd ON i.input = fwd.code
        )
        SELECT code FROM fwd ORDER BY code
        """,
        (code,),
    ).fetchall()
    out = []
    for r in rows:
        b = _batch(conn, r["code"])
        if b["problems"]:
            out.append({"code": b["code"], "stage": b["stage"], "flight": b["flight"], "problems": [p["text"] for p in b["problems"]]})
    return out


@router.get("/batches/{code}")
def get_batch(code: str):
    with connect() as conn:
        row = _batch(conn, _clean_code(code))
    if not row:
        raise HTTPException(status_code=404, detail="No such batch")
    return row


@router.get("/diet")
def diet_lists():
    """The allergen and diet tags, and the special meal codes with what each rules out."""
    return {
        "allergens": ALLERGENS,
        "diet_tags": DIET_TAGS,
        "meal_codes": {k: {"name": n, "excludes": [t for t in TAGS if t in banned]} for k, (n, banned) in MEAL_CODES.items()},
    }


def _add_inputs(conn, code: str, stage: str, inputs: list[Input], user_id: int):
    """Link inputs to a batch, checking each is a registered, open batch of the stage before."""
    want = INPUT_STAGE.get(stage)
    if inputs and not want:
        raise HTTPException(status_code=422, detail="An ingredient lot is not made from other batches")
    seen = set()
    for inp in inputs:
        if inp.code in seen:
            raise HTTPException(status_code=422, detail=f"{inp.code} is listed twice")
        seen.add(inp.code)
        row = conn.execute(
            "SELECT stage, active, quantity, quantity_unit, expires_at, expires_at < now() AS expired FROM batches WHERE code = %s FOR UPDATE", (inp.code,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"{inp.code} is not registered")
        if row["stage"] != want:
            raise HTTPException(
                status_code=422,
                detail=f"{inp.code} is {STAGE_NAME[row['stage']]}. {STAGE_NAME[stage].capitalize()} is made from {STAGE_PLURAL[want]}.",
            )
        if not row["active"]:
            raise HTTPException(status_code=409, detail=f"{inp.code} is closed")
        if row["expired"]:
            raise HTTPException(status_code=409, detail=f"{inp.code} expired on {row['expires_at']:%d %b %Y, %H:%M}. Expired food can't be used.")
        if row["quantity"] is not None:
            used = conn.execute("SELECT COALESCE(sum(amount), 0) AS n FROM batch_inputs WHERE input = %s", (inp.code,)).fetchone()["n"]
            if used >= row["quantity"] - 1e-9:
                raise HTTPException(status_code=409, detail=f"All of {inp.code} is used up: its {_fmt(row['quantity'])} {row['quantity_unit'] or ''} went into other batches")
        if inp.amount is not None:
            unit = row["quantity_unit"] or ""
            if unit in WHOLE_UNITS and inp.amount != int(inp.amount):
                raise HTTPException(status_code=422, detail=f"The amount of {inp.code} is in {unit}: use a whole number")
            if row["quantity"] is not None:
                used = conn.execute("SELECT COALESCE(sum(amount), 0) AS n FROM batch_inputs WHERE input = %s", (inp.code,)).fetchone()["n"]
                left = row["quantity"] - used
                if inp.amount > left + 1e-9:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Only {_fmt(max(left, 0))} {unit} of {inp.code} is left ({_fmt(row['quantity'])} {unit}, {_fmt(used)} {unit} already used), not {_fmt(inp.amount)} {unit}",
                    )
        done = conn.execute(
            "INSERT INTO batch_inputs (batch, input, amount, user_id) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING input",
            (code, inp.code, inp.amount, user_id),
        ).fetchone()
        if not done:
            raise HTTPException(status_code=409, detail=f"{inp.code} is already linked to {code}")


@router.post("/batches", status_code=201)
def create_batch(body: NewBatch, user: dict = Depends(current_user)):
    """Register a batch, with what it was made from. Any signed-in user (data loggers do this on the scan page)."""
    with connect() as conn:
        row = conn.execute(
            """
            INSERT INTO batches (code, stage, name, quantity, quantity_unit, supplier, supplier_lot, flight, expires_at,
                                 contains, may_contain, halal, meal_code)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (code) DO NOTHING RETURNING code
            """,
            (
                body.code, body.stage, body.name.strip(), body.quantity, _blank(body.quantity_unit),
                _blank(body.supplier), _blank(body.supplier_lot), _blank(body.flight), body.expires_at,
                body.contains, body.may_contain, body.halal, body.meal_code,
            ),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=409, detail="A batch with that code exists already")
        # Inside the same transaction: a bad input undoes the whole registration
        _add_inputs(conn, body.code, body.stage, body.inputs, user["id"])
        row = _batch(conn, body.code)
        if row["stage"] != "ingredient":  # a non-halal lot can be received (and closed); using it is what's refused
            _refuse_new_problems(row)
        return row


@router.post("/batches/{code}/inputs", status_code=201)
def add_inputs(code: str, body: NewInputs, user: dict = Depends(current_user)):
    """Link more inputs to a batch registered earlier (e.g. one more ingredient lot). Any signed-in user."""
    code = _clean_code(code)
    with connect() as conn:
        batch = conn.execute("SELECT stage FROM batches WHERE code = %s FOR UPDATE", (code,)).fetchone()
        if not batch:
            raise HTTPException(status_code=404, detail="No such batch")
        before = _hard(_batch(conn, code))
        _add_inputs(conn, code, batch["stage"], body.inputs, user["id"])
        row = _batch(conn, code)
        _refuse_new_problems(row, before)
        return row


@router.patch("/batches/{code}")
def update_batch(code: str, body: BatchChange, user: dict = Depends(admin_user)):
    changes = body.model_dump(exclude_unset=True)
    _closing(changes, user)
    if changes.get("active") is True:  # reopened: no longer dispatched either
        changes["dispatched_at"] = changes["dispatched_by"] = None
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    for k in ("flight", "quantity_unit", "supplier", "supplier_lot"):
        if k in changes:
            changes[k] = _blank(changes[k])
    for k in ("contains", "may_contain"):
        if k in changes and changes[k] is None:
            changes[k] = []
    if not changes:
        raise HTTPException(status_code=400, detail="Nothing to change")
    sets = ", ".join(f"{k} = %s" for k in changes)  # keys come from the model, not the client
    code = _clean_code(code)
    with connect() as conn:
        old = conn.execute("SELECT stage, quantity, quantity_unit FROM batches WHERE code = %s FOR UPDATE", (code,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="No such batch")
        if "quantity" in changes or "quantity_unit" in changes:
            try:
                _check_quantity(changes.get("quantity", old["quantity"]), changes.get("quantity_unit", old["quantity_unit"]), old["stage"])
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e))
        if changes.get("flight") and old["stage"] != "meal":
            raise HTTPException(status_code=422, detail="Only meal batches have a flight")
        if (changes.get("supplier") or changes.get("supplier_lot")) and old["stage"] != "ingredient":
            raise HTTPException(status_code=422, detail="Only ingredient lots have a supplier")
        if (changes.get("contains") or changes.get("may_contain") or changes.get("halal") is not None) and old["stage"] != "ingredient":
            raise HTTPException(status_code=422, detail="Allergens and halal are recorded on ingredient lots; production and meal batches get them from their lots")
        if changes.get("meal_code") and old["stage"] != "meal":
            raise HTTPException(status_code=422, detail="Only meal batches have a special meal code")
        before = _hard(_batch(conn, code))
        if not conn.execute(f"UPDATE batches SET {sets} WHERE code = %s RETURNING code", (*changes.values(), code)).fetchone():
            raise HTTPException(status_code=404, detail="No such batch")
        row = _batch(conn, code)
        if "meal_code" in changes:
            _refuse_new_problems(row, before)
        # Correcting a lot (e.g. the supplier reports milk it didn't declare) is always saved:
        # the batches made from it then show the problem, and the answer lists them.
        if old["stage"] == "ingredient" and {"contains", "may_contain", "halal"} & changes.keys():
            row["affected"] = _affected(conn, code)
        return row


class Dispatch(BaseModel):
    flight: str | None = Field(default=None, max_length=20, pattern=FLIGHT)  # needed when the batch has none yet

    _fl = field_validator("flight", mode="before")(lambda v: _flight(v) or None)


@router.post("/batches/{code}/dispatch")
def dispatch_batch(code: str, body: Dispatch, user: dict = Depends(current_user)):
    """A meal batch leaves on its flight: sets the flight (if it had none) and closes the batch, recording
    when and by whom. Any signed-in user (data loggers do it on the scan page when the trolley goes out).
    Refused for a batch that could not be loaded (allergen against its special meal, not halal), an
    expired one, or a flight other than the one it was registered for (an admin changes that first)."""
    code = _clean_code(code)
    with connect() as conn:
        b = conn.execute("SELECT stage, active, flight, dispatched_at, expires_at < now() AS expired FROM batches WHERE code = %s FOR UPDATE", (code,)).fetchone()
        if not b:
            raise HTTPException(status_code=404, detail="No such batch")
        if b["stage"] != "meal":
            raise HTTPException(status_code=422, detail=f"{code} is {STAGE_NAME[b['stage']]}. Only meal batches go on a flight.")
        if not b["active"]:
            raise HTTPException(status_code=409, detail=f"{code} was dispatched on {b['flight']} already" if b["dispatched_at"] else f"{code} is closed")
        flight = body.flight or b["flight"]
        if not flight:
            raise HTTPException(status_code=422, detail=f"{code} has no flight yet: give the flight it goes on, e.g. EK202")
        if b["flight"] and body.flight and body.flight != b["flight"]:
            raise HTTPException(status_code=409, detail=f"{code} is for {b['flight']}, not {body.flight}. An admin can change its flight first.")
        if b["expired"]:
            raise HTTPException(status_code=409, detail=f"{code} is past its use-by and can't go on a flight")
        problems = _batch(conn, code)["problems"]
        if problems:
            raise HTTPException(status_code=409, detail=f"{code} can't go on a flight: {' · '.join(p['text'] for p in problems)}")
        conn.execute(
            """
            UPDATE batches SET flight = %s, active = false, closed_at = now(), closed_by = %s, dispatched_at = now(), dispatched_by = %s
            WHERE code = %s
            """,
            (flight, user["name"], user["name"], code),
        )
        return _batch(conn, code)


@router.delete("/batches/{code}", status_code=204)
def delete_batch(code: str, _: dict = Depends(admin_user)):
    """Remove a batch registered by mistake, with its scans and its links to what it was made from.
    Not one that went into another batch: that batch's trace would break. Close it instead."""
    code = _clean_code(code)
    with connect() as conn:
        if not conn.execute("SELECT 1 FROM batches WHERE code = %s FOR UPDATE", (code,)).fetchone():
            raise HTTPException(status_code=404, detail="No such batch")
        used = [r["batch"] for r in conn.execute("SELECT batch FROM batch_inputs WHERE input = %s ORDER BY batch", (code,)).fetchall()]
        if used:
            raise HTTPException(
                status_code=409,
                detail=f"{code} can't be deleted: it went into {', '.join(used)}. Delete {'that' if len(used) == 1 else 'those'} first, or close {code} instead.",
            )
        conn.execute("DELETE FROM batch_inputs WHERE batch = %s", (code,))
        conn.execute("DELETE FROM assignments WHERE batch = %s", (code,))
        conn.execute("DELETE FROM batches WHERE code = %s", (code,))


# ---- assignments (the scans) ----

class Assign(BaseModel):
    batch: str = Field(min_length=1, max_length=40)
    container: str | None = Field(default=None, max_length=40)  # null = take the batch out of its unit

    _up = field_validator("batch", "container", mode="before")(_upper)


@router.post("/assignments", status_code=201)
def assign(body: Assign, user: dict = Depends(current_user)):
    """Put a batch in a unit (or move it from the one it is in). Any signed-in user."""
    with connect() as conn:
        # Lock the batch row so two scans of the same batch at once are recorded one after the other
        batch = conn.execute("SELECT code, active FROM batches WHERE code = %s FOR UPDATE", (body.batch,)).fetchone()
        if not batch:
            raise HTTPException(status_code=404, detail=f"Batch {body.batch} is not registered")
        if not batch["active"]:
            raise HTTPException(status_code=409, detail=f"Batch {body.batch} is closed")
        if body.container:
            unit = conn.execute("SELECT code, active, kind FROM containers WHERE code = %s", (body.container,)).fetchone()
            if not unit:
                raise HTTPException(status_code=404, detail=f"Unit {body.container} is not registered")
            if not unit["active"]:
                raise HTTPException(status_code=409, detail=f"Unit {body.container} is out of service")
            # Loading for a flight (truck or trolley): not a batch that breaks its rules (allergen or
            # diet against its special meal code, not halal, or a special meal that can't be checked).
            # Fridges and cold rooms are fine: that is where it waits while someone sorts it out.
            if unit["kind"] in LOADING_KINDS:
                problems = _batch(conn, body.batch)["problems"]
                if problems:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{body.batch} can't be loaded: {' · '.join(p['text'] for p in problems)}. Keep it in a fridge or cold room until it is fixed.",
                    )

        prev = conn.execute(
            "SELECT container FROM assignments WHERE batch = %s ORDER BY assigned_at DESC, id DESC LIMIT 1", (body.batch,)
        ).fetchone()
        previous = prev["container"] if prev else None
        if prev and previous == body.container:
            raise HTTPException(status_code=409, detail=f"Batch {body.batch} is already {'in ' + previous if previous else 'out of any unit'}")
        if not prev and body.container is None:
            raise HTTPException(status_code=409, detail=f"Batch {body.batch} is not in any unit")

        row = conn.execute(
            "INSERT INTO assignments (batch, container, user_id) VALUES (%s, %s, %s) RETURNING id, batch, container, assigned_at",
            (body.batch, body.container, user["id"]),
        ).fetchone()
    return {**row, "previous": previous, "assigned_by": user["name"]}


@router.get("/assignments")
def list_assignments(
    batch: str | None = Query(default=None, max_length=40),
    container: str | None = Query(default=None, max_length=40),
    since: datetime | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
):
    """The scans, newest first. Filter by batch, unit (moves in or out of it) and/or time."""
    where, args = [], []
    if batch:
        where.append("a.batch = %s")
        args.append(batch.strip().upper())
    if container:
        where.append("(a.container = %s OR prev.container = %s)")
        args += [container.strip().upper()] * 2
    if since:
        where.append("a.assigned_at > %s")
        args.append(since)
    sql = """
        SELECT a.id, a.batch, b.name, b.stage, a.container, prev.container AS previous, a.assigned_at, u.name AS assigned_by
        FROM assignments a
        JOIN batches b ON b.code = a.batch
        JOIN users u ON u.id = a.user_id
        LEFT JOIN LATERAL (
            SELECT container FROM assignments p
            WHERE p.batch = a.batch AND (p.assigned_at, p.id) < (a.assigned_at, a.id)
            ORDER BY p.assigned_at DESC, p.id DESC LIMIT 1
        ) prev ON true
    """
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY a.assigned_at DESC, a.id DESC LIMIT %s"
    with connect() as conn:
        try:
            return conn.execute(sql, (*args, limit)).fetchall()
        except psycopg.errors.DataError:
            raise HTTPException(status_code=400, detail="Invalid filter")
