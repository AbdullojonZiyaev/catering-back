# Catering Sensor API

FastAPI + PostgreSQL service that stores readings from the sensor units, and batch tracking: ingredient lots,
production batches and meal batches, what each was made from, and which truck, trolley, fridge or cold room
each one is in. The dashboard (`../dashboard`) shows both.

## Run

```bash
cp .env.example .env      # then set your own passwords and key
docker compose up --build
```

The API listens on `http://127.0.0.1:8000` (interactive docs at `/docs`). The tables are created
automatically on start-up (existing data is kept).

### First admin account

Accounts are made by an admin, so the first one is made on the server:

```bash
docker compose exec api python manage.py create-user admin --name "Your Name" --role admin
docker compose exec api python manage.py set-password ali     # forgotten password / unlock
docker compose exec api python manage.py list-users
```

It asks for the password. After that, admins add the data logger accounts in the dashboard
(**Batch tracking → Manage**).

## Endpoints

| Method | Path | What it does |
|---|---|---|
| GET | `/health` | `200` when the database answers, `503` when it doesn't |
| POST | `/api/readings` | Store one reading `{device, status?, temperature, humidity}`. Device key in the body (`"key"`) or the `X-Device-Key` header. `status` (default `NORMAL`, upper-case letters, digits, `_`): a fault such as `SENSOR_ERROR` may send `temperature` and `humidity` as `null`; a `NORMAL` reading needs both. Optional network and node health: `rssi` (dBm, −127 to 0), `seq` (message number since boot), `uptime_s`, `free_heap` (bytes), `last_send_ms` (how long the previous send took, 0–600000), `wifi_reconnects` (since boot), `reset_reason` (`POWER_ON`, `BROWNOUT`, `PANIC`, `WATCHDOG`, …), `time_synced` (the node's clock was set), `min_free_heap` (lowest free memory since boot), `send_failures` (failed uploads since boot); and, sent only in the first message after a boot or a Wi-Fi reconnect, `firmware_version`, `boot_count`, `bssid`, `channel`, `chip_model`, `chip_revision` (newer ESP32 cores send e.g. `301` for v3.1) and `mac`. These diagnostics never reject a reading: a value out of range or in an unexpected form is stored empty. Buffering: `timestamp` (when it was taken, Unix seconds; milliseconds are recognised), `queued` (sent from the node's buffer), `queue_size` (readings still waiting). The reading is stored at `timestamp` (`measured_at`, `time_source: device`) when the node doesn't send `time_synced: false` and the time is at most 5 min ahead of the server and at most 30 days old; otherwise at the time it arrived (`time_source: server`), keeping what was sent in `device_time`. A reading sent again (same device, trusted `timestamp` and `seq`) is stored once: the answer is `200` with `"duplicate": true` instead of `201`; either way the node can drop it from its buffer |
| GET | `/api/readings` | Newest first by the time they were taken (`measured_at`; `received_at` is when they arrived), with every stored field. `since` filters on `measured_at`. Query: `device`, `since` (ISO time), `limit` (1–5000, default 200), `include_test` |
| GET | `/api/devices` | Each device with its latest reading by `measured_at` (`status`, values), `last_seen` (when it last sent anything), last-seen time, reading count, and its last good temperature (`last_ok_temperature`, `last_ok_at`) |

Batch tracking (`tracking.py`, `auth.py`). Reads are open; 🔒 = signed in (`Authorization: Bearer <token>`),
🔒A = admin.

| Method | Path | What it does |
|---|---|---|
| POST | `/api/auth/login` | `{username, password}` → `{token, expires_at, user}`. Session lasts 12 h. 5 wrong passwords lock the account for 5 min |
| POST | `/api/auth/logout` | 🔒 End the session |
| GET | `/api/auth/me` | 🔒 Who is signed in |
| POST | `/api/auth/password` | 🔒 `{current, new}` change your own password |
| GET / POST | `/api/users` | 🔒A List / add accounts `{username, name, role: logger\|admin, password}` |
| PATCH | `/api/users/{username}` | 🔒A Change `name`, `role`, `active`, `password` (disabling or resetting signs them out) |
| GET | `/api/containers` | Units (trucks, trolleys, fridges, cold rooms). `include_inactive=true` for out-of-service ones |
| POST / PATCH | `/api/containers`, `/api/containers/{code}` | 🔒A Add `{code, name, kind, device?}` / change. `device` = the sensor ID in `readings` fitted to it. `active: false` takes it out of service and records `closed_at`, `closed_by` |
| DELETE | `/api/containers/{code}` | 🔒A Remove a unit added by mistake. Refused (409) once anything was scanned into it: take it out of service instead |
| GET | `/api/batches` | Batches with where each is now (`container`, `assigned_at`, `assigned_by`), what each was made from (`inputs: [{code, amount}]`) and went into (`used_in: [codes]`, `used_amount`: the amounts given, summed). Query: `stage`, `container`, `include_inactive`. Also the allergen fields below (`contains_all`, `halal_status`, `problems`, ...) |
| GET | `/api/batches/{code}` | One batch |
| GET | `/api/diet` | The allergen and diet tags and the special meal codes, with what each code rules out |
| POST | `/api/batches` | 🔒 Register `{code, stage, name, quantity?, quantity_unit?, supplier?, supplier_lot?, flight?, expires_at?, contains?, may_contain?, halal?, meal_code?, inputs?: [{code, amount?}]}`. A bad input undoes the whole registration. Refused (422) if it breaks the allergen / halal rules below |
| POST | `/api/batches/{code}/inputs` | 🔒 Link more inputs later `{inputs: [{code, amount?}]}`. Refused (422) if a new input breaks the rules |
| PATCH | `/api/batches/{code}` | 🔒A Change the details (`active: false` closes it and records `closed_at`, `closed_by`; `true` reopens). The stage can't change. Changing a lot's `contains`, `may_contain` or `halal` is always saved and returns `affected`: the batches made from it that now have a problem |
| POST | `/api/batches/{code}/dispatch` | 🔒 `{flight?}` a meal batch leaves on its flight: sets `flight` (needed only if it has none) and closes it, recording `dispatched_at`, `dispatched_by` (and `closed_at`, `closed_by`). Refused for other stages, closed or expired batches, a flight other than the one set (409: an admin changes it first) and batches with allergen / halal `problems` (409). Reopening (`PATCH active: true`) undoes it |
| DELETE | `/api/batches/{code}` | 🔒A Remove a batch registered by mistake, with its scans and input links. Refused (409) if it went into another batch: close it instead |
| POST | `/api/assignments` | 🔒 `{batch, container}` put a batch in a unit, or move it (`container: null` takes it out). Returns `previous` |
| GET | `/api/assignments` | Scan history, newest first, with `previous` unit and who scanned. Query: `batch`, `container`, `since`, `limit` |

Allergens, diet and halal (`tracking.py`, `GET /api/diet` for the lists):

- Recorded on **ingredient lots** when received: `contains` (the 14 major allergens, e.g. `gluten`, `milk`,
  `tree_nuts`, plus diet tags such as `beef`, `poultry`, `gelatine`, `honey`, `root_veg`), `may_contain`
  (allergens as traces) and `halal` (`true` certificate seen, `false` not halal, `null` not recorded).
- **Production and meal batches** get them from every lot they were made from, all the way back
  (`contains_all`, `may_contain_all`, `halal_status`: `yes` / `no` / `unknown`). They can't be typed on them.
- A **meal batch** can have a special meal code (`meal_code`: `GFML`, `VGML`, `NLML`, `AVML`, `VJML`, `HNML`,
  `BBML`, `KSML`, `BLML`, `DBML`, `LFML`, `LSML`, `CHML`, as on the Emirates dietary page). Each code rules out
  some tags (GFML: gluten; NLML: milk; VGML: meat, poultry, fish, seafood, egg, milk, honey, gelatine, ...).
  The ones that depend on the recipe (low salt, diabetic, ...) rule out nothing here.
- `problems` lists what is wrong: `halal` (a lot is not halal certified: all meals must be halal), `diet`
  (the meal code rules out something a lot contains, naming the lot) and `unchecked` (a special meal with a
  production or meal batch that has nothing linked, so its ingredients are unknown). `warnings`: halal not
  recorded for a lot, or traces (`may_contain`) of something the meal code rules out.
- Registering, linking or setting a meal code that would add a `halal` or `diet` problem is refused (422).
  A batch with **any** problem can't be scanned into a truck or trolley (409); fridges and cold rooms are fine.
  So when a supplier reports an undeclared allergen, correcting the lot blocks every special meal made from it.

Alerts (`alerts.py`). Everyone sees the same alerts, and they are kept after they end, with what was done:

| Method | Path | What it does |
|---|---|---|
| GET | `/api/alerts` | Newest first. Query: `status` (`open`, `closed`, `all`), `since` (open ones plus those ended after it), `device`, `limit` (1–2000, default 200) |
| POST | `/api/alerts/{id}/handled` | 🔒 `{action, note?}` record what was done (also after it ended). Stores `handled_at`, `handled_by`. 409 if already recorded |
| DELETE | `/api/alerts/{id}/handled` | 🔒 Undo it: the person who recorded it, or an admin |
| GET | `/api/settings/safe-range` | The safe temperature range `{lsl, usl, updated_at, updated_by}` alerts are raised against (default 20–25 °C) |
| PATCH | `/api/settings/safe-range` | 🔒A `{lsl, usl}` change it for everyone (USL at least 0.5 °C above LSL, both −60 to 125). Applies from the next reading |

How alerts are raised (only `sensor` readings; `test` readings never raise one):

- `warm` / `cold`: a reading above USL / below LSL opens one; more readings outside update `last_value`,
  `worst_value` and `readings`; the first reading back inside closes it (`ended_at`). The range in force when
  it opened is kept (`lsl`, `usl`).
- `sensor_error`: a reading with a status other than `NORMAL` opens one (`status` keeps what the node sent,
  `readings` counts the fault reports); the next `NORMAL` reading closes it. Fault readings don't change the
  temperature alert.
- `offline`: every minute the API checks each sensor fitted to a unit in service. Quiet for 5 min and 5 usual
  intervals (but under 7 days) opens one, starting at the last reading; the next reading closes it.
- Times are when readings were taken (`measured_at`). A buffered reading older than the sensor's newest one
  changes the past: the sensor's temperature and fault alerts are recalculated from the start of the alert it
  falls in. Rows are reused where they overlap, so ids and recorded fixes stay (a fix stays with the excursion
  that was going on when it was recorded); alerts with nothing behind them any more are removed unless a fix
  was recorded. `offline` alerts use arrival times (no messages arrived) and end when anything arrives.
- `units` and `batches` record the units the sensor is fitted to and every open batch inside them while the
  alert lasted (the batches to check in a recall). At most one temperature and one offline alert are open per
  sensor.

The three stages (`stage`), as in the process flow:

| Stage | Is | Made from | Example |
|---|---|---|---|
| `ingredient` | an ingredient lot received from a supplier (`supplier`, `supplier_lot`) | nothing | L-1, 20 kg chicken breast |
| `production` | a dish cooked in the kitchen | ingredient lots | P-1, 15 kg grilled chicken |
| `meal` | meals assembled for a flight (`flight`) | production batches | M-1, 120 chicken & rice meals |

The API refuses other links (a meal made straight from a lot, a lot made from anything), closed or unknown
inputs, and the same input twice, so traces only go one way and can't loop. `amount` is optional and in the
input's `quantity_unit`. Any stage can be scanned into a unit. Links can't be removed (audit trail).

**Validation** (422 with a plain-words `detail`, e.g. "Quantity must be more than 0"):

- quantity and amounts: above 0, at most 1,000,000; whole numbers for `pcs`, `portions`, `meals`
- `quantity_unit` must fit the stage: lots `kg`/`L`/`pcs`, production `kg`/`L`/`portions`, meals `meals`; needed when a quantity is given
- an input's `amount` can't be more than what is left of it (its quantity minus the amounts already linked)
- an input can't be expired (`expires_at` passed) or used up (amounts linked reach its quantity)
- `flight` like `EK202` (spaces removed, upper-cased); only on meal batches. `supplier` / `supplier_lot` only on lots
- `expires_at` on registration: not in the past, not more than 10 years away
- names are trimmed and can't be blank; codes `A–Z 0–9 - _`; sensor IDs `A–Z a–z 0–9 - _`; usernames `a–z 0–9 . _ -` (2–40); passwords 8+

Codes (batch and unit) are 1–40 of `A–Z 0–9 - _` and stored upper-case. The QR labels hold a link to the
dashboard's scan page, e.g. `https://<server>/#/scan?batch=M-1042`.

**Upgrading an existing database:** on start-up the API renames `batches.meal` to `name`, adds the new
columns and makes `quantity` a decimal. Existing batches become meal batches (`stage = 'meal'`). Nothing is
deleted. It also adds `closed_at` / `closed_by` to batches and units; ones already closed get the time of
the upgrade.

```bash
curl -X POST http://127.0.0.1:8000/api/readings \
  -H 'Content-Type: application/json' -H "X-Device-Key: $DEVICE_API_KEY" \
  -d '{"device": "C05", "temperature": 3.4, "humidity": 61.2}'
```

`temperature` must be between −60 and 125 °C, `humidity` between 0 and 100 %, `source` is `sensor`
(default) or `test`. Test readings are hidden from the GET endpoints unless `include_test=true`.

## Notes

- `.env` holds secrets and is ignored by git. Only `.env.example` is committed.
- The read endpoints have no login (the operator dashboard reads them without signing in). Through the
  dashboard's nginx they are public, including batch codes and the names of the people who scanned.
  Limit who can reach the server (AWS security group) if that matters.
- Passwords are stored as scrypt hashes; session tokens only as SHA-256 hashes.
- Upgrading: the `settings` and `alerts` tables are created on start. Alerts begin with the first reading
  after the upgrade (older readings are not replayed). The safe range starts at 20–25 °C: an admin sets the
  real one on the dashboard's Control chart page.
- The API also joins the Docker network `catering` (created by this compose project). The dashboard's nginx
  joins it too and forwards its `/backend/*` requests to `http://api:8000`, so start this project first.
- `CORS_ORIGINS` lists the browser origins allowed to call the API directly (default: the dashboard dev
  server). Not needed when the dashboard's dev server forwards `/backend` to the API.
- The stored format is one temperature and humidity per device, timed when the server receives it. The
  dashboard's **Sensor readings → Best case** view shows the full message format it was designed for.
