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
-- Status the node reports for the sensor (NORMAL, SENSOR_ERROR, ...). A faulty sensor sends no values.
ALTER TABLE readings ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'NORMAL';
ALTER TABLE readings ALTER COLUMN temperature DROP NOT NULL;
ALTER TABLE readings ALTER COLUMN humidity DROP NOT NULL;
-- Network and node health, sent with each reading (all optional; older firmware leaves them empty):
--   rssi            Wi-Fi signal, dBm              last_send_ms     how long the previous send took
--   seq             message number since boot      wifi_reconnects  Wi-Fi reconnections since boot
--   uptime_s        seconds since boot             free_heap        free memory, bytes
--   reset_reason    why the node last started (POWER_ON, BROWNOUT, PANIC, WATCHDOG, ...)
ALTER TABLE readings ADD COLUMN IF NOT EXISTS rssi SMALLINT;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS seq BIGINT;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS uptime_s BIGINT;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS free_heap INTEGER;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS last_send_ms INTEGER;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS wifi_reconnects INTEGER;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS reset_reason TEXT;

-- Buffered readings: the node keeps readings while offline and sends them later, with its own time.
--   measured_at  when the reading was taken: the node's "timestamp" when it is plausible, else when received
--   device_time  the node's timestamp as sent (kept even when not trusted, to show a wrong clock)
--   time_source  'device' (measured_at from the node) or 'server' (no or implausible timestamp)
--   queued       sent from the node's buffer;  queue_size: readings still waiting on the node
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'readings' AND column_name = 'measured_at') THEN
        ALTER TABLE readings ADD COLUMN measured_at TIMESTAMPTZ;
        UPDATE readings SET measured_at = received_at;
        ALTER TABLE readings ALTER COLUMN measured_at SET DEFAULT now();
        ALTER TABLE readings ALTER COLUMN measured_at SET NOT NULL;
    END IF;
END $$;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS device_time TIMESTAMPTZ;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS time_source TEXT NOT NULL DEFAULT 'server';
ALTER TABLE readings ADD COLUMN IF NOT EXISTS queued BOOLEAN;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS queue_size INTEGER;
CREATE INDEX IF NOT EXISTS readings_device_measured ON readings (device, measured_at DESC);
CREATE INDEX IF NOT EXISTS readings_measured ON readings (measured_at DESC);
-- A buffered reading sent twice (the node retries when it didn't get the answer) is stored once.
-- Only when the node's time is trusted: an unset clock restarts from zero at every boot, so two
-- different readings can carry the same time; storing a rare repeat is better than losing a reading.
DROP INDEX IF EXISTS readings_once;
CREATE UNIQUE INDEX IF NOT EXISTS readings_once_trusted ON readings (device, device_time, (coalesce(seq, -1)))
    WHERE device_time IS NOT NULL AND time_source = 'device';

-- More node diagnostics (all optional). Sent with every message:
--   time_synced      the node's clock was set (NTP) when the reading was taken
--   min_free_heap    lowest free memory since boot, bytes   send_failures  failed uploads since boot
-- Sent in the first message after a boot or a Wi-Fi reconnect only (empty in the others):
--   firmware_version, boot_count (restarts ever, kept in flash), bssid and channel (the access point),
--   chip_model, chip_revision (e.g. 301 = v3.1), mac
ALTER TABLE readings ADD COLUMN IF NOT EXISTS time_synced BOOLEAN;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS min_free_heap INTEGER;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS send_failures INTEGER;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS firmware_version TEXT;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS boot_count INTEGER;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS bssid TEXT;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS channel SMALLINT;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS chip_model TEXT;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS chip_revision INTEGER;
ALTER TABLE readings ADD COLUMN IF NOT EXISTS mac TEXT;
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

-- Allergens, diet and halal (see tracking.py). Recorded on ingredient lots; production and meal
-- batches get them from their lots. meal_code: the special meal a meal batch is (GFML, VGML, ...).
ALTER TABLE batches ADD COLUMN IF NOT EXISTS contains    TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE batches ADD COLUMN IF NOT EXISTS may_contain TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE batches ADD COLUMN IF NOT EXISTS halal       BOOLEAN;
ALTER TABLE batches ADD COLUMN IF NOT EXISTS meal_code   TEXT;

-- A meal batch dispatched to its flight (POST /api/batches/{code}/dispatch): closed, with when and by whom.
-- NULL for batches closed any other way. Reopening the batch clears it.
ALTER TABLE batches ADD COLUMN IF NOT EXISTS dispatched_at TIMESTAMPTZ;
ALTER TABLE batches ADD COLUMN IF NOT EXISTS dispatched_by TEXT;
UPDATE containers SET closed_at = now() WHERE NOT active AND closed_at IS NULL;

-- Settings shared by everyone. safe_range: the temperature range (°C) alerts are raised against.
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT        PRIMARY KEY,
    value      JSONB       NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT
);
INSERT INTO settings (key, value) VALUES ('safe_range', '{"lsl": 20, "usl": 25}') ON CONFLICT DO NOTHING;

-- Every alert, kept after it ends (the record of excursions and what was done about them).
--   warm / cold  a sensor read above / below the safe range; ends at the first reading back inside
--   offline      a sensor fitted to a unit stopped sending; ends when data comes back
--   sensor_error the node reports the sensor as faulty (status other than NORMAL); ends at the next NORMAL reading
-- units / batches: the units the sensor is fitted to and every batch inside them while it lasted.
-- At most one open alert of each group per sensor: temperature (warm/cold), offline, sensor_error.
CREATE TABLE IF NOT EXISTS alerts (
    id           BIGSERIAL        PRIMARY KEY,
    device       TEXT             NOT NULL,
    kind         TEXT             NOT NULL,
    started_at   TIMESTAMPTZ      NOT NULL,
    ended_at     TIMESTAMPTZ,
    lsl          DOUBLE PRECISION,
    usl          DOUBLE PRECISION,
    last_value   DOUBLE PRECISION,
    worst_value  DOUBLE PRECISION,
    readings     INTEGER          NOT NULL DEFAULT 0,
    units        TEXT[]           NOT NULL DEFAULT '{}',
    batches      TEXT[]           NOT NULL DEFAULT '{}',
    handled_at   TIMESTAMPTZ,
    handled_by   TEXT,
    handled_user BIGINT           REFERENCES users (id),
    action       TEXT,
    note         TEXT,
    CHECK (ended_at IS NULL OR ended_at >= started_at)
);
ALTER TABLE alerts ADD COLUMN IF NOT EXISTS status TEXT;  -- sensor_error: the status the node sent
ALTER TABLE alerts DROP CONSTRAINT IF EXISTS alerts_kind_check;
ALTER TABLE alerts ADD CONSTRAINT alerts_kind_check CHECK (kind IN ('warm', 'cold', 'offline', 'sensor_error'));
DROP INDEX IF EXISTS alerts_one_open;
CREATE UNIQUE INDEX IF NOT EXISTS alerts_one_open_each ON alerts (device, (CASE WHEN kind IN ('warm', 'cold') THEN 'temp' ELSE kind END))
    WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS alerts_time ON alerts (started_at DESC);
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
