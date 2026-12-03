"""Sign-in for data loggers and admins: accounts, password hashing, session tokens."""

import base64
import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from db import connect

SESSION_HOURS = 12  # one shift
MAX_FAILS = 5  # wrong passwords in a row before the account is locked for a while
LOCK_S = 5 * 60

USERNAME = r"^[a-z0-9._-]{2,40}$"
Role = Literal["logger", "admin"]

router = APIRouter(prefix="/api")


# ---- passwords (scrypt from the standard library, no extra dependency) ----

_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"scrypt${_N}${_R}${_P}${b64(salt)}${b64(digest)}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


# Spent on unknown usernames too, so the answer time does not reveal which usernames exist
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


# ---- sessions ----

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(authorization: str | None = Header(default=None)) -> dict:
    """The signed-in user, from the "Authorization: Bearer <token>" header."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Sign in first")
    token = authorization[7:].strip()
    with connect() as conn:
        user = conn.execute(
            """
            SELECT u.id, u.username, u.name, u.role
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = %s AND s.expires_at > now() AND u.active
            """,
            (_token_hash(token),),
        ).fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="Signed out: sign in again")
    return user


def admin_user(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can do this")
    return user


def public(user: dict) -> dict:
    return {"username": user["username"], "name": user["name"], "role": user["role"]}


# ---- sign in / out ----

class Login(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=200)


# username -> [failures, locked until]. In memory: the API runs as one process.
_fails: dict[str, list[float]] = {}


@router.post("/auth/login")
def login(body: Login):
    username = body.username.strip().lower()
    fails, until = _fails.get(username, [0, 0])
    if until > time.time():
        raise HTTPException(status_code=429, detail=f"Too many wrong passwords. Try again in {int(until - time.time()) // 60 + 1} min")

    with connect() as conn:
        user = conn.execute("SELECT id, username, name, role, password_hash, active FROM users WHERE username = %s", (username,)).fetchone()
        ok = check_password(body.password, user["password_hash"] if user else _DUMMY_HASH) and bool(user) and user["active"]
        if not ok:
            fails += 1
            _fails[username] = [0, time.time() + LOCK_S] if fails >= MAX_FAILS else [fails, 0]
            raise HTTPException(status_code=401, detail="Wrong username or password")
        _fails.pop(username, None)

        token = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)
        conn.execute("DELETE FROM sessions WHERE expires_at < now()")
        conn.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)", (_token_hash(token), user["id"], expires))
    return {"token": token, "expires_at": expires, "user": public(user)}


@router.post("/auth/logout", status_code=204)
def logout(authorization: str | None = Header(default=None)):
    if authorization and authorization.lower().startswith("bearer "):
        with connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = %s", (_token_hash(authorization[7:].strip()),))
    return Response(status_code=204)


@router.get("/auth/me")
def me(user: dict = Depends(current_user)):
    return public(user)


class PasswordChange(BaseModel):
    current: str = Field(min_length=1, max_length=200)
    new: str = Field(min_length=8, max_length=200)


@router.post("/auth/password", status_code=204)
def change_password(body: PasswordChange, user: dict = Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id = %s", (user["id"],)).fetchone()
        if not check_password(body.current, row["password_hash"]):
            raise HTTPException(status_code=400, detail="Current password is wrong")
        conn.execute("UPDATE users SET password_hash = %s WHERE id = %s", (hash_password(body.new), user["id"]))
    return Response(status_code=204)


# ---- accounts (admin only) ----

def _strip(v):
    return " ".join(v.split()) if isinstance(v, str) else v


class NewUser(BaseModel):
    username: str = Field(pattern=USERNAME)
    name: str = Field(min_length=1, max_length=80)
    role: Role = "logger"
    password: str = Field(min_length=8, max_length=200)

    _st = field_validator("name", mode="before")(_strip)
    _lo = field_validator("username", mode="before")(lambda v: v.strip().lower() if isinstance(v, str) else v)


class UserChange(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    role: Role | None = None
    active: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=200)

    _st = field_validator("name", mode="before")(_strip)


USER_COLS = "username, name, role, active, created_at"


@router.get("/users")
def list_users(_: dict = Depends(admin_user)):
    with connect() as conn:
        return conn.execute(f"SELECT {USER_COLS} FROM users ORDER BY active DESC, name").fetchall()


@router.post("/users", status_code=201)
def create_user(body: NewUser, _: dict = Depends(admin_user)):
    with connect() as conn:
        row = conn.execute(
            f"INSERT INTO users (username, name, role, password_hash) VALUES (%s, %s, %s, %s) ON CONFLICT (username) DO NOTHING RETURNING {USER_COLS}",
            (body.username, body.name.strip(), body.role, hash_password(body.password)),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=409, detail="That username is taken")
    return row


@router.patch("/users/{username}")
def update_user(username: str, body: UserChange, admin: dict = Depends(admin_user)):
    if username == admin["username"] and (body.role == "logger" or body.active is False):
        raise HTTPException(status_code=400, detail="You can't remove your own admin access")
    sets, args = [], []
    if body.name is not None:
        sets.append("name = %s")
        args.append(body.name.strip())
    if body.role is not None:
        sets.append("role = %s")
        args.append(body.role)
    if body.active is not None:
        sets.append("active = %s")
        args.append(body.active)
    if body.password is not None:
        sets.append("password_hash = %s")
        args.append(hash_password(body.password))
    if not sets:
        raise HTTPException(status_code=400, detail="Nothing to change")
    with connect() as conn:
        row = conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE username = %s RETURNING id, {USER_COLS}", (*args, username)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="No such user")
        if body.active is False or body.password is not None:
            # Signed out everywhere: a disabled account or a reset password stops working at once
            conn.execute("DELETE FROM sessions WHERE user_id = %s", (row.pop("id"),))
        else:
            row.pop("id")
    return row
