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

-- Three stages, as in the process flow:
--   ingredient  an ingredient lot received from a supplier          (e.g. 20 kg chicken breast)
--   production  a dish cooked from ingredient lots                  (e.g. 15 kg grilled chicken)
--   meal        a meal assembled from production batches, for a flight (e.g. 120 chicken + rice meals)
-- Any stage can be scanned into a unit. "quantity_unit" says what quantity counts (kg, L, pcs, meals).
CREATE TABLE IF NOT EXISTS batches (
    code          TEXT             PRIMARY KEY,
    stage         TEXT             NOT NULL DEFAULT 'meal' CHECK (stage IN ('ingredient', 'production', 'meal')),
    name          TEXT             NOT NULL,
    quantity      DOUBLE PRECISION CHECK (quantity > 0),
    quantity_unit TEXT,
    supplier      TEXT,
    supplier_lot  TEXT,
    flight        TEXT,
    expires_at    TIMESTAMPTZ,
    active        BOOLEAN          NOT NULL DEFAULT true,
    created_at    TIMESTAMPTZ      NOT NULL DEFAULT now()
);

-- Databases made before the three stages: one meal-only batches table. Bring it up to date.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'batches' AND column_name = 'meal') THEN
        ALTER TABLE batches RENAME COLUMN meal TO name;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'batches' AND column_name = 'stage') THEN
        ALTER TABLE batches ADD COLUMN stage TEXT NOT NULL DEFAULT 'meal' CHECK (stage IN ('ingredient', 'production', 'meal'));
        ALTER TABLE batches ADD COLUMN quantity_unit TEXT;
        ALTER TABLE batches ADD COLUMN supplier TEXT;
        ALTER TABLE batches ADD COLUMN supplier_lot TEXT;
        UPDATE batches SET quantity_unit = 'meals' WHERE quantity IS NOT NULL;
    END IF;
    IF (SELECT data_type FROM information_schema.columns WHERE table_name = 'batches' AND column_name = 'quantity') = 'integer' THEN
        ALTER TABLE batches ALTER COLUMN quantity TYPE DOUBLE PRECISION;
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS batches_stage ON batches (stage, created_at DESC);

-- What each batch was made from: production <- ingredient lots, meal <- production batches.
-- "amount" (optional) is in the input's quantity_unit, e.g. 4 (kg) of lot L-12.
CREATE TABLE IF NOT EXISTS batch_inputs (
    batch      TEXT             NOT NULL REFERENCES batches (code),
    input      TEXT             NOT NULL REFERENCES batches (code),
    amount     DOUBLE PRECISION CHECK (amount > 0),
    user_id    BIGINT           NOT NULL REFERENCES users (id),
    created_at TIMESTAMPTZ      NOT NULL DEFAULT now(),
    PRIMARY KEY (batch, input),
    CHECK (batch <> input)
);
CREATE INDEX IF NOT EXISTS batch_inputs_input ON batch_inputs (input);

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

-- When a batch was closed / a unit taken out of service, and by whom (the "Closed" list).
-- Rows closed before these columns existed get the time of the upgrade.
ALTER TABLE batches ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ;
ALTER TABLE batches ADD COLUMN IF NOT EXISTS closed_by TEXT;
ALTER TABLE containers ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ;
ALTER TABLE containers ADD COLUMN IF NOT EXISTS closed_by TEXT;
UPDATE batches SET closed_at = now() WHERE NOT active AND closed_at IS NULL;
UPDATE containers SET closed_at = now() WHERE NOT active AND closed_at IS NULL;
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
