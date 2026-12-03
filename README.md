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
| POST | `/api/readings` | Store one reading. Device key in the body (`"key"`) or the `X-Device-Key` header |
| GET | `/api/readings` | Newest readings first. Query: `device`, `since` (ISO time), `limit` (1–5000, default 200), `include_test` |
| GET | `/api/devices` | Each device with its latest reading, last-seen time and reading count |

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
| GET | `/api/batches` | Batches with where each is now (`container`, `assigned_at`, `assigned_by`), what each was made from (`inputs: [{code, amount}]`) and went into (`used_in: [codes]`, `used_amount`: the amounts given, summed). Query: `stage`, `container`, `include_inactive` |
| GET | `/api/batches/{code}` | One batch |
| POST | `/api/batches` | 🔒 Register `{code, stage, name, quantity?, quantity_unit?, supplier?, supplier_lot?, flight?, expires_at?, inputs?: [{code, amount?}]}`. A bad input undoes the whole registration |
| POST | `/api/batches/{code}/inputs` | 🔒 Link more inputs later `{inputs: [{code, amount?}]}` |
| PATCH | `/api/batches/{code}` | 🔒A Change the details (`active: false` closes it and records `closed_at`, `closed_by`; `true` reopens). The stage can't change |
| DELETE | `/api/batches/{code}` | 🔒A Remove a batch registered by mistake, with its scans and input links. Refused (409) if it went into another batch: close it instead |
| POST | `/api/assignments` | 🔒 `{batch, container}` put a batch in a unit, or move it (`container: null` takes it out). Returns `previous` |
| GET | `/api/assignments` | Scan history, newest first, with `previous` unit and who scanned. Query: `batch`, `container`, `since`, `limit` |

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
- The API also joins the Docker network `catering` (created by this compose project). The dashboard's nginx
  joins it too and forwards its `/backend/*` requests to `http://api:8000`, so start this project first.
- `CORS_ORIGINS` lists the browser origins allowed to call the API directly (default: the dashboard dev
  server). Not needed when the dashboard's dev server forwards `/backend` to the API.
- The stored format is one temperature and humidity per device, timed when the server receives it. The
  dashboard's **Sensor readings → Best case** view shows the full message format it was designed for.
