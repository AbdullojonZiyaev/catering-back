"""Account admin from the command line. The first admin has to be made here.

    docker compose exec api python manage.py create-user admin --name "Admin" --role admin
    docker compose exec api python manage.py set-password ali
    docker compose exec api python manage.py list-users

The password is asked for (not typed on the command line, so it stays out of the shell history).
"""

import argparse
import getpass
import re
import sys

from auth import USERNAME, hash_password
from db import connect, create_schema


def ask_password() -> str:
    pw = getpass.getpass("Password (8+ characters): ")
    if len(pw) < 8:
        sys.exit("Too short: use at least 8 characters.")
    if getpass.getpass("Same again: ") != pw:
        sys.exit("The two passwords differ.")
    return pw


def main():
    ap = argparse.ArgumentParser(description="Manage data logger / admin accounts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user")
    c.add_argument("username")
    c.add_argument("--name", required=True)
    c.add_argument("--role", choices=["logger", "admin"], default="logger")
    p = sub.add_parser("set-password")
    p.add_argument("username")
    sub.add_parser("list-users")
    args = ap.parse_args()

    create_schema()
    with connect() as conn:
        if args.cmd == "create-user":
            username = args.username.strip().lower()
            if not re.match(USERNAME, username):
                sys.exit("Username: 2–40 of a-z, 0-9, dot, dash, underscore.")
            row = conn.execute(
                "INSERT INTO users (username, name, role, password_hash) VALUES (%s, %s, %s, %s) ON CONFLICT (username) DO NOTHING RETURNING username",
                (username, args.name.strip(), args.role, hash_password(ask_password())),
            ).fetchone()
            print(f"Created {args.role} {username}." if row else f"{username} exists already (use set-password).")
        elif args.cmd == "set-password":
            row = conn.execute("SELECT id FROM users WHERE username = %s", (args.username.lower(),)).fetchone()
            if not row:
                sys.exit("No such user.")
            conn.execute("UPDATE users SET password_hash = %s, active = true WHERE id = %s", (hash_password(ask_password()), row["id"]))
            conn.execute("DELETE FROM sessions WHERE user_id = %s", (row["id"],))
            print("Password set; the account is active and signed out everywhere.")
        else:
            for u in conn.execute("SELECT username, name, role, active FROM users ORDER BY username").fetchall():
                print(f"{u['username']:<20} {u['name']:<25} {u['role']:<7} {'' if u['active'] else 'disabled'}")


if __name__ == "__main__":
    main()
