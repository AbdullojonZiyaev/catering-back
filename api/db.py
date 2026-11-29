import os

import psycopg
from psycopg.rows import dict_row

# Created on start-up so a fresh database works without manual steps.
# Every statement is idempotent, so an existing database just gets the new tables.
SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    id          BIGSERIAL PRIMARY KEY,
    device      TEXT             NOT NULL,
    temperature DOUBLE PRECISION NOT NULL,
    humidity    DOUBLE PRECISION NOT NULL,
    source      TEXT             NOT NULL DEFAULT 'sensor'
                CHECK (source IN ('sensor', 'test')),
    received_at TIMESTAMPTZ      NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS readings_device_time ON readings (device, received_at DESC);
CREATE INDEX IF NOT EXISTS readings_time ON readings (received_at DESC);

-- People who sign in: data loggers scan batches into units, admins also manage the lists.
CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT        NOT NULL UNIQUE,
    name          TEXT        NOT NULL,
    role          TEXT        NOT NULL CHECK (role IN ('logger', 'admin')),
    password_hash TEXT        NOT NULL,
    active        BOOLEAN     NOT NULL DEFAULT true,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Sign-in sessions. Only a hash of the token is stored.
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT        PRIMARY KEY,
    user_id    BIGINT      NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);

-- Trucks, trolleys, fridges, cold rooms. "device" is the sensor (readings.device) fitted to it, if any.
CREATE TABLE IF NOT EXISTS containers (
    code       TEXT        PRIMARY KEY,
    name       TEXT        NOT NULL,
    kind       TEXT        NOT NULL CHECK (kind IN ('truck', 'trolley', 'fridge', 'cold_room', 'other')),
    device     TEXT,
    active     BOOLEAN     NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS batches (
    code       TEXT        PRIMARY KEY,
    meal       TEXT        NOT NULL,
    quantity   INTEGER     CHECK (quantity > 0),
    flight     TEXT,
    expires_at TIMESTAMPTZ,
    active     BOOLEAN     NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Every scan. A batch is in the container of its newest row; container NULL = taken out of any unit.
CREATE TABLE IF NOT EXISTS assignments (
    id          BIGSERIAL   PRIMARY KEY,
    batch       TEXT        NOT NULL REFERENCES batches (code),
    container   TEXT        REFERENCES containers (code),
    user_id     BIGINT      NOT NULL REFERENCES users (id),
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS assignments_batch_time ON assignments (batch, assigned_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS assignments_time ON assignments (assigned_at DESC, id DESC);
"""


def connect():
    return psycopg.connect(
        host=os.environ.get("POSTGRES_HOST", "db"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=5,
        row_factory=dict_row,
    )


def create_schema():
    with connect() as conn:
        conn.execute(SCHEMA)
