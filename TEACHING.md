# Tomato Live — Backend Mastery Guide

A dense, line-by-line teaching document for the order-dispatch + live-tracking backend.
Read it once to understand the system, then again with the code open. Then break it yourself.

---

## 0. The goal (in one paragraph)

Customers place orders. Restaurants mark them ready. The nearest free rider gets a 30-second offer. No order goes to two riders. No rider exceeds capacity. Customers watch the rider move live with an ETA. Payment must succeed before the order is accepted. Every answer AI support gives is grounded in real data — never invented.

One deployable: FastAPI API + SQLModel/SQLite (dev) / Postgres (prod) + Redis (GEO, queue, offline TTL) + a standalone dispatch worker process.

---

## 1. Module map (every file, what it owns)

| File | Responsibility |
|------|----------------|
| `app/main.py` | App factory, CORS, error handler, routers, `/health` |
| `app/core/config.py` | Env-driven settings (`pydantic-settings`), cached via `lru_cache` |
| `app/core/security.py` | JWT issue/verify, bcrypt hash, `get_current_user`, `require_role` |
| `app/core/errors.py` | One error shape: `{error, message, detail}` |
| `app/core/validation.py` | Shared validators: non-empty, email, positive, lat/lng |
| `app/core/idempotency.py` | Redis-backed idempotency-key store (retry guard) |
| `app/core/redis_client.py` | Real Redis if reachable, else in-memory `FakeRedis` for dev |
| `app/db/session.py` | SQLAlchemy engine, `SessionLocal`, `get_db` (one session per request) |
| `app/models/*.py` | SQLModel tables: User, Order, Rider, RiderLocation, Offer, PaymentEvent, OrderStatusHistory |
| `app/schemas/*.py` | Pydantic request/response shapes |
| `app/api/deps.py` | `DbSession`, `CurrentUser`, role dependencies |
| `app/api/v1/endpoints/*.py` | HTTP contracts: auth, orders, riders, payments, support, eval |
| `app/services/dispatch.py` | Nearest-rider math, offer creation, atomic accept, expiry, capacity release |
| `app/services/tracking.py` | SSE `ConnectionManager`, haversine, ETA, `publish_tracking` |
| `app/worker/dispatch_worker.py` | Standalone queue loop: pop order → dispatch → expiry ticker |
| `scripts/simulate.py` | End-to-end load simulator (200 orders, 100 riders) |
| `alembic/versions/*.py` | Migrations: initial schema + pending-offer uniqueness index |
| `tests/` | pytest: auth/CRUD/idempotency/webhook + dispatch race/capacity/expiry/e2e |

---

## 2. Data model & state machine

Tables (from `app/models/`):

- `users`: id, email (unique), password_hash, role(customer\|restaurant\|rider\|admin), created_at
- `orders`: id, customer_id, restaurant_id, rider_id (nullable), status, total, restaurant_lat/lng, idempotency_key (unique), paid, timestamps
- `order_status_history`: id, order_id, status, changed_at (audit trail — AI support reads this only)
- `riders`: id, user_id (unique), capacity, current_load, status(online\|offline\|busy), last_seen, lat, lng
- `rider_locations`: id, rider_id, lat, lng, ts (append-only history; Redis GEO is the fast live view)
- `offers`: id, order_id, rider_id, status(pending\|accepted\|expired\|rejected), created_at, expires_at
- `payment_events`: id, provider_event_id (unique), order_id, type, amount, processed_at

State machine (legal transitions only):

```
PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED
PLACED/ACCEPTED/READY -> CANCELLED
```

- `ACCEPTED` requires `paid == True` (payment webhook sets it).
- Cancellation allowed from PLACED / ACCEPTED / READY only.

Why a history table? So AI support never guesses — it reads `order_status_history` and reports real status. "Never invent a status" is a security/correctness rule, not a UX nicety.

---

## 3. Requirement walkthrough (M1–M7)

### M1 — Auth & roles
`security.py`: `create_access_token(subject, role)` signs a JWT with `sub`, `role`, `iat`, `exp`. `decode_token` verifies signature + expiry; on failure raises 401. `get_current_user` pulls the Bearer token, returns `{"sub", "role"}`. `require_role([...])` 403s on mismatch. Passwords hashed with bcrypt (`passlib`).

Error format: every failure uses `AppError` → `{error, message, detail}`. One shape everywhere — clients parse one way.

Validation (`validation.py`): non-empty fields, email regex, positive totals, lat/lng range [-90,90]/[-180,180].

### M2 — Order state machine + idempotency
`ALLOWED_TRANSITIONS` map in `orders.py`. `transition_order_status` rejects illegal moves with 409. `ACCEPTED` gated on `order.paid`. Role enforcement: restaurants can't set PICKED_UP/DELIVERED; riders can't set ACCEPTED/READY; riders can only touch their own orders (`order.rider_id == user sub`).

Idempotent creation: `POST /api/orders` with `Idempotency-Key` header. On retry with the same key, return the stored response instead of duplicating. Redis stores key→response (TTL 24h).

### M3 — Rider locations
`POST /riders/:id/location`: append to `rider_locations` (Postgres), write Redis GEO `GEOADD riders:pos <lng> <lat> <rider_id>`, set `rider:<id>:seen` TTL 60s, update `rider.lat/lng/last_seen`, status=online.

Offline detection: `now() - last_seen > 60s` → offline. Redis TTL expires the seen key; the worker/GEO staleness drives offline status. Riders silent 60s drop out of dispatch.

### M4 — Dispatch (the core, concurrency-safe)
Worker pops `READY` orders from a Redis queue (`BLPOP dispatch:queue`). For each:

1. `SELECT ... WHERE id=? FOR UPDATE SKIP LOCKED` — locks the order row; only one worker holds it. SQLite ignores `SKIP LOCKED` (dev), but the partial unique index is the backstop.
2. Inside the transaction: check no existing `pending` offer for this order (DB partial unique index `uq_offers_order_pending` is the ceiling; the in-transaction check is the first line of defense).
3. Find nearest online rider under capacity via Redis GEO `GEORADIUS` (fast), fall back to DB haversine scan.
4. Atomic capacity guard: `UPDATE riders SET current_load=current_load+1 WHERE id=? AND current_load < capacity`. Affected 0 = full → try next rider.
5. `INSERT offer (pending, expires_at=now()+30s)`, commit. One offer per order.
6. 30s expiry ticker flips stale pending offers to `expired`, sets order back to `READY`, re-enqueues.

Double assignment is impossible because:
- The order row is locked per transaction (`FOR UPDATE`).
- Only one pending offer per order (partial unique index → `IntegrityError` catch).
- Offer accept is atomic: `UPDATE offers SET status='accepted' WHERE id=? AND status='pending' AND expires_at > now()`; 0 rows affected = 410 (gone) / 409 (conflict).

### M5 — Live tracking (SSE)
`GET /orders/:id/track` → `text/event-stream`. `ConnectionManager` holds an `asyncio.Queue` per `order_id`. On connect, send a snapshot. Loop `queue.get()` and yield `data: ...\n\n`. On disconnect, `CancelledError` → `disconnect`.

`publish_tracking(order_id, event)` → Redis publish (for multi-instance bridging) + `manager.broadcast(order_id, event)` (in-process queue push). Rider location pings broadcast to each of the rider's active orders with `rider_location` event + ETA (haversine / ~15 km/h = 4.17 m/s). Customers see the rider move and ETA update in real time.

### M6 — Payment webhook
`POST /payments/webhook` (no auth — signature verified):
1. Read **raw body** (not parsed JSON).
2. Header `X-Signature: t=<unix>,v1=<hex>`.
3. Compute `HMAC-SHA256(secret, f"{t}.{raw_body}")`; compare with `hmac.compare_digest` (constant-time → timing-attack safe).
4. Replay guard: reject if `|now - t| > 300s`.
5. Idempotent: `INSERT payment_events(provider_event_id ...)` on conflict → nothing; already processed → 200.
6. On `payment.succeeded` + new event: `order.paid = True`; if order is `READY`, enqueue dispatch.

Secret: `WEBHOOK_SECRET=whsec_aiopen_r2_test` (set via env, never hardcoded).

### M7 — AI support
`POST /support/ask {question, order_id?}`. Tools: `get_order`, `get_rider_location`, `get_status_history` — all read real DB rows. System prompt: answer only from tool output, say "unknown" if missing, never invent.

Delay classifier: no offer accepted → "rider not assigned"; rider offline >60s → "rider offline"; restaurant not READY → "restaurant delayed"; in transit but slow → "traffic/route". Returns classification + grounded answer.

---

## 4. Concurrency & correctness (the invariants)

**No double assignment:**
1. Order row lock (`FOR UPDATE`) inside the dispatch transaction — two workers can't hold the same row; the second `SKIP LOCKED`s.
2. DB partial unique index: at most one `pending` offer per order.
3. `IntegrityError` catch in `create_offers` → another worker won, back off.
4. Accept claims atomically with `status='pending' AND expires_at > now()`.

**No capacity overrun:**
`UPDATE riders SET current_load=current_load+1 WHERE id=? AND current_load < capacity` — conditional increment. Released on DELIVERED/CANCELLED via `release_rider_capacity`.

**Payment-before-accept:**
`transition_order_status` checks `order.paid` for `ACCEPTED`. `accept_offer` also checks `order.paid` (both HTTP and dispatch paths enforced — root-cause fix in one shared function, not duplicated in every caller).

**Idempotency everywhere:**
Order creation (Idempotency-Key), payment webhook (provider_event_id unique), accept (pending-claim atomic).

---

## 5. The break/fix lessons (read these carefully)

These are the real flaws we found, broke, and fixed. Each is a pattern that reappears in almost every backend.

| # | Flaw | Consequence | Fix |
|---|------|-------------|-----|
| 1 | `db: DbSession = None` / `user = None` in endpoint signatures | FastAPI does NOT inject when a default exists → `db`/`user` are `None` → 500 on every rider request | Use annotated `Depends` types with **no default**; never wrap a dependency in `= None` |
| 2 | `OrderCreate` lacked `customer_id` | `payload.customer_id` → `AttributeError`; restaurants couldn't create orders for customers | Added `customer_id` to schema; require it for non-customer roles |
| 3 | Expired offers never re-enqueued | Order stuck at `READY` forever after timeout; never offered to next rider | `expire_offers` now calls `enqueue_dispatch(order.id)` |
| 4 | Rider capacity never released | Rider load stays at 1 forever → rider appears full after one order | `release_rider_capacity` called on DELIVERED/CANCELLED |
| 5 | SSE never received live updates | `publish_tracking` only Redis-published; nothing forwarded to SSE queues → customers saw only a snapshot | `publish_tracking` now also calls `manager.broadcast`; `broadcast` made sync |
| 6 | `FakeRedis.georadius` returned distance `0.0` | "Nearest rider" was arbitrary, not nearest | Real haversine + sort by distance |
| 7 | `accept_offer` set `order.status = "ACCEPTED"` unconditionally | Regressed a `READY` order back to `ACCEPTED` → `READY→PICKED_UP` became illegal | Only set `ACCEPTED` if order is `PLACED`; otherwise keep status (dispatch only offers `READY`) |
| 8 | `accept_offer` mutated `offer.status` before the payment check | SQLAlchemy auto-flush persisted a partially-mutated offer on rejection | Validate `order.paid` BEFORE any state mutation |
| 9 | Rider could transition another rider's order | Rider B could mark Rider A's order DELIVERED | `transition_order_status` rejects rider unless `order.rider_id == user sub` |

**Meta-lesson:** fix in the shared function, not in every caller. One guard in `accept_offer` protects every path that accepts; one guard in `transition_order_status` protects every status change. Patching only the endpoint named in a bug report leaves every sibling caller broken.

---

## 6. How to run it

### Prerequisites
```bash
pip install -r requirements.txt
cp .env.example .env   # set JWT_SECRET (never hardcode)
```

Dev `.env` already points `DATABASE_URL` at SQLite and `WEBHOOK_SECRET=whsec_aiopen_r2_test`. Redis is optional (in-memory fallback) for single-process dev.

### Migrations
```bash
alembic upgrade head          # creates tables + pending-offer uniqueness index
```

### Run (single terminal, dev)
Terminal 1 — API:
```bash
uvicorn app.main:app --reload --port 8000
```
Terminal 2 — dispatch worker (must run separately; never inside the HTTP request):
```bash
python app/worker/dispatch_worker.py
```
Open `http://localhost:8000/docs`.

### Docker (prod-ish)
```bash
docker compose up   # postgres + redis + app + worker; app runs migrations on start
```

### Tests
```bash
pytest tests/       # 12 tests: auth/CRUD/idempotency/webhook + dispatch race/capacity/expiry/unpaid-accept/e2e
```
Run 3+ times to catch shared-state (FakeRedis/DB) pollution between modules.

### Simulator (needs Redis for server↔worker process sharing)
```bash
TOMATO_BASE_URL=http://localhost:8000 python scripts/simulate.py --orders 200 --riders 100
```
Spawns the dispatch worker, runs the full flow, asserts every order ends `DELIVERED`. Without Redis, server and worker don't share queue/GEO (FakeRedis is per-process), so the simulator won't converge — that's why Redis is required for multi-process deploy.

---

## 7. Security checklist

- [ ] JWT secret is env-provided, never in code.
- [ ] Passwords bcrypt, never plaintext.
- [ ] `hmac.compare_digest` for webhook signature (constant-time).
- [ ] Raw body verified before parsing (signature covers exact bytes).
- [ ] Replay window 300s on webhook timestamp.
- [ ] `Idempotency-Key` on order creation; `provider_event_id` unique on payments.
- [ ] Role checks on every mutating endpoint; ownership checks on rider/order access.
- [ ] Error format `{error, message, detail}` — no stack traces leaked to clients.
- [ ] AI support reads status from DB/history only; never invents.

---

## 8. Scaling & production notes

- Dev = SQLite. Prod = Postgres (`FOR UPDATE SKIP LOCKED` works natively; SQLite ignores it — the unique-index backstop covers dev).
- Redis GEO `GEOADD` O(log N), `GEORADIUS` bounded by radius. 5s pings × 100 riders = 20 writes/s — trivial.
- `rider_locations` table is append-only; archive/partition later if needed.
- SSE `ConnectionManager` is in-process. Behind multiple instances, add a Redis pub/sub subscriber per instance that forwards to the local manager (otherwise a customer on instance A won't see a location broadcast from instance B).
- Dispatch worker is a separate process; scale workers, but `SKIP LOCKED` + unique index keep them safe.
- `create_offers` DB fallback scans all online riders (O(n)) — fine for hundreds, replace with GEO-first (already the fast path) for thousands.
- No rate limiting, no batching, no surge — those are "good to have / bonus," not core. Add only when measured.

---

## 9. Mastery checklist (you should be able to do each)

- [ ] Explain how double assignment is prevented (3 layers: row lock, unique index, atomic accept).
- [ ] Explain what happens when a rider accepts after the 30s timeout (410/409, order re-queued to next rider).
- [ ] Explain how location writes scale (Redis GEO + TTL, offline at 60s).
- [ ] Write a valid webhook signature (`t=<ts>,v1=<HMAC-SHA256(secret, f"{ts}.{raw}")>`).
- [ ] Trace one order end-to-end: PLACED → paid → ACCEPTED → READY → offer → accept → PICKED_UP → DELIVERED, with capacity incremented then released.
- [ ] Add a new endpoint following the existing pattern (router + schema + model + deps + error format).
- [ ] Run `alembic upgrade head`, `pytest`, the simulator.
- [ ] Debug a 500 by tracing the dependency chain (is `Depends` actually injected?).

---

## 10. Self-check: break it yourself (do this before you claim mastery)

1. Comment out the `release_rider_capacity` call → verify capacity never drops below 1 after delivery.
2. Remove the `status='pending' AND expires_at > now()` condition in accept → verify late accepts succeed (they shouldn't).
3. Remove the `order.paid` check in `accept_offer` → verify an unpaid order gets accepted (it shouldn't).
4. Run 20 concurrent `create_offers` on one READY order → verify exactly one offer (tests already do this; watch it pass).
5. Hit the webhook with a forged signature → verify 401. Replay an old timestamp → verify 401.

If any of those "shouldn't" actually do, you found a bug — fix it in the shared function, add a test, re-run everything.

---

Built per `PLAN.md` (phases 1–12 complete). Stack: Python 3.13, FastAPI, SQLModel, Redis, JWT, pytest. One deployable, clear modules, stdlib-leaning where possible.

---

## 11. Backend topic reference (compile these before an interview)

### Auth & sessions
- JWT: issue (`create_access_token`) signs `{sub, role, iat, exp}` with HS256 + `JWT_SECRET`; verify signature + expiry on each request; 401 on failure.
- Bearer token in `Authorization` header; `get_current_user` returns `{"sub", "role"}`.
- `require_role([roles])` → 403 on mismatch. Role-scoped endpoints: customer/restaurant/rider/admin.
- Passwords: bcrypt via `passlib`, stored as hash only — never plaintext, never reversible.
- `JWT_SECRET` must come from env, never hardcoded.

### Orders & state machine
- Transitions: `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED`; `PLACED/ACCEPTED/READY -> CANCELLED`.
- `ACCEPTED` requires `order.paid == True` (payment webhook sets it).
- `transition_order_status` rejects illegal moves with 409; enforces role + ownership (rider only touches own orders).
- Cancelling rejects live offers (`status='rejected'`) and frees rider capacity slots.

### Idempotency
- Order creation: `Idempotency-Key` header → Redis key→response, TTL 24h; retry returns stored response, no duplicate.
- Payment webhook: `provider_event_id` unique constraint → already-processed → 200, no double credit.
- Offer accept: atomic `status='pending' AND expires_at > now()` → exactly one accept wins.

### Dispatch & concurrency
- Worker pops `READY` orders from Redis queue (`BLPOP dispatch:queue`).
- `SELECT ... FOR UPDATE SKIP LOCKED` locks order row — one worker per order (SQLite ignores SKIP LOCKED; unique index is the backstop).
- Partial unique index `uq_offers_order_pending`: at most one pending offer per order.
- Nearest rider via Redis GEO `GEORADIUS`; DB haversine fallback.
- Atomic capacity: `UPDATE riders SET current_load=current_load+1 WHERE id=? AND current_load < capacity`; affected 0 = full.
- Offer: `pending`, `expires_at = now() + 30s`.
- Expiry ticker: stale pending → `expired`, order back to `READY`, re-enqueued, rider slot released.
- Accept atomic claim: `UPDATE offers SET status='accepted' WHERE id=? AND status='pending' AND expires_at > now()`; 0 rows → 410 (expired) / 409 (conflict).
- No double assignment: 3 layers (row lock, unique index, atomic accept).
- No capacity overrun: conditional increment + release on DELIVERED/CANCELLED.

### Locations & live tracking
- `POST /riders/:id/location`: append `rider_locations`, Redis `GEOADD riders:pos`, `rider:<id>:seen` TTL 60s, update rider lat/lng/last_seen, status=online.
- Offline: `now() - last_seen > 60s` → dropped from dispatch.
- SSE `GET /orders/:id/track` → `text/event-stream`; `ConnectionManager` holds `asyncio.Queue` per order_id; snapshot on connect; `queue.get()` loop yields `data: ...\n\n`; disconnect → `CancelledError` → `disconnect`.
- `publish_tracking`: Redis pub/sub (multi-instance bridge) + `manager.broadcast` (in-process). Rider pings broadcast to active orders with `rider_location` + ETA (haversine / 4.17 m/s ≈ 15 km/h).

### Payment webhook
- No auth; signature verified instead.
- Raw body verified before parsing (signature covers exact bytes).
- Header `X-Signature: t=<unix>,v1=<hex>`; compute `HMAC-SHA256(secret, f"{t}.{raw_body}")`; `hmac.compare_digest` (constant-time).
- Replay guard: reject `|now - t| > 300s`.
- `WEBHOOK_SECRET=whsec_aiopen_r2_test` via env.
- On `payment.succeeded` + new event: `order.paid = True`; if `READY`, enqueue dispatch.
- Error shape `{error, message, detail}`; no stack traces leaked.

### AI support
- `POST /support/ask {question, order_id?}`; tools read real DB rows only (`get_order`, `get_rider_location`, `get_status_history`).
- Answer only from tool output; "unknown" if missing; never invent status.

### Observability / ops
- `/health` → `{"status": "ok"}`.
- Rate limiting fixed-window per IP (120/min) → 429 when blocked.
- Alembic migrations for schema changes.
- Logs: no stack traces to clients; server-side logging only.

---

## 12. Interview questions (backend) — expect these or close variants

**Auth & security**
1. How do you issue and verify a JWT? What fields are in the payload and how is expiry enforced?
2. Why must `JWT_SECRET` come from env and never be hardcoded?
3. How are passwords stored? Why bcrypt over plaintext or fast hashes?
4. How does role-based access control work here? What HTTP status for missing role (403) vs missing auth (401)?
5. How do you prevent a rider from touching another rider's order? (ownership check `order.rider_id == user sub`)

**Orders & state machine**
6. List every legal order transition. Which ones require payment?
7. What happens if a restaurant tries `ACCEPTED` before the webhook sets `paid=True`? (409)
8. What statuses allow cancellation? What does cancel do to live offers and rider capacity?

**Idempotency**
9. How does `Idempotency-Key` prevent duplicate orders on retry?
10. How is the payment webhook made idempotent? (`provider_event_id` unique constraint)
11. What makes offer accept idempotent? (atomic pending-claim)

**Dispatch & concurrency (the core)**
12. How is double assignment of one order to two riders prevented? (3 layers: row lock `FOR UPDATE SKIP LOCKED`, unique index `uq_offers_order_pending`, atomic accept `status='pending' AND expires_at > now()`)
13. What does `SKIP LOCKED` do, and why is the partial unique index still needed in dev (SQLite ignores SKIP LOCKED)?
14. How is rider capacity guarded against overrun? (`current_load < capacity` conditional increment)
15. When is a rider's capacity slot released? (DELIVERED, CANCELLED, and on offer expiry)
16. What happens when a rider accepts after the 30s window? (410/409; order re-queued to next rider)
17. How do you find the nearest available rider? (Redis GEO `GEORADIUS`, haversine fallback)
18. What does the expiry ticker do to stale pending offers? (flips to expired, order back to READY, re-enqueue, release slot)

**Locations & tracking**
19. How does a rider publish location, and when are they considered offline? (`GEOADD`, `rider:<id>:seen` TTL 60s; offline at >60s silent)
20. How does SSE live tracking work? (`ConnectionManager`, queue per order_id, snapshot on connect, `data: ...\n\n` stream)
21. How is ETA computed? (haversine distance / 4.17 m/s ≈ 15 km/h)
22. What breaks SSE behind multiple app instances, and how do you fix it? (in-process manager; add Redis pub/sub subscriber per instance forwarding to local manager)

**Payment webhook**
23. Walk through verifying a webhook signature step by step. (raw body, `t=<ts>,v1=<HMAC-SHA256(secret, f"{ts}.{raw}")>`, `hmac.compare_digest`, 300s replay window)
24. Why verify the raw body before parsing JSON? (signature covers exact bytes; parsing can alter them)
25. What is the replay window and why does it matter? (300s; rejects old/replayed timestamps)

**Testing & ops**
26. How do you run the tests and why run them 3+ times? (`pytest tests/`; catch FakeRedis/DB shared-state pollution between modules)
27. How do you run migrations? (`alembic upgrade head`)
28. What error shape does every failure use, and why no stack traces to clients? (`{error, message, detail}`; leak prevention)
29. How does AI support avoid inventing status? (reads DB/history only via tools; "unknown" if missing)

**Deploy**
30. What env vars are required in production? (`DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, `WEBHOOK_SECRET`, `INLINE_DISPATCH_WORKER=1` for single-container free tier)

**Meta / break-it questions**
31. Remove `release_rider_capacity` — what breaks? (capacity never drops below 1 after delivery; rider stuck full)
32. Remove `status='pending' AND expires_at > now()` — what breaks? (late accepts succeed; they shouldn't)
33. Remove `order.paid` check in `accept_offer` — what breaks? (unpaid order accepted; it shouldn't)
34. Run 20 concurrent `create_offers` on one READY order — what should you see? (exactly one offer)

---

## 13. How to operate and run this project

### One-line status
Runnable and tested: `pytest tests/` → 25 passed. No git repo initialized yet (run `git init` if you want version control).

### Prerequisites
```bash
pip install -r requirements.txt
cp .env.example .env   # set JWT_SECRET (never hardcode); WEBHOOK_SECRET=whsec_aiopen_r2_test
```
Dev `.env` already points `DATABASE_URL` at SQLite and `WEBHOOK_SECRET=whsec_aiopen_r2_test`. Redis is optional in dev (in-memory fallback), but server and worker share queue/GEO only through real Redis.

### Migrations (run once, then on each schema change)
```bash
alembic upgrade head   # creates tables + partial unique index (one pending offer per order)
```

### Run locally (two terminals)

Terminal 1 — API:
```bash
uvicorn app.main:app --reload --port 8000
```

Terminal 2 — dispatch worker (required separate process; never inside the HTTP request):
```bash
python app/worker/dispatch_worker.py
```

Open `http://localhost:8000/docs`.

### Run with Docker (postgres + redis + app + worker)
```bash
docker compose up   # app runs migrations on start
```

### Tests
```bash
pytest tests/       # 25 tests: auth/CRUD/idempotency/webhook + dispatch race/capacity/expiry/e2e
```
Run 3+ times to rule out shared-state pollution between modules.

### End-to-end simulator (needs real Redis + Postgres)
```bash
docker compose up -d postgres redis
# run API + worker, then:
TOMATO_BASE_URL=http://localhost:8000 python scripts/simulate.py --orders 200 --riders 100
```
Asserts every order ends `DELIVERED`.

### Free deploy today (Render + Neon/Supabase + Upstash)

| Piece | Free option |
|---|---|
| App (web service) | Render free tier (`*.onrender.com`) |
| Postgres | Neon or Supabase free tier |
| Redis | Upstash free tier |

Steps:
1. Push repo to GitHub.
2. Render → New → Web Service, connect repo.
3. Build command: `pip install -r requirements.txt && alembic upgrade head`
4. Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
5. Render env vars: `DATABASE_URL` (Neon/Supabase Postgres), `REDIS_URL` (Upstash `rediss://`), `JWT_SECRET` (random strong string), `WEBHOOK_SECRET=whsec_aiopen_r2_test`, `INLINE_DISPATCH_WORKER=1`, `ENABLE_EVAL=1` (only if you need `/api/eval/actors`).
6. Deploy. Open `https://<service>.onrender.com/docs` and `/health`.

Notes: Render free services spin down after ~15 min inactivity (cold start on first request); in-process worker spins down with it — fine for a demo, not for 24/7 delivery ops. For always-on, run docker-compose on any $5-10/mo VM (Hetzner, AWS EC2 free tier) with Postgres + Redis on the same box.

### API contract (prefix `/api`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/auth/register` | none | register + JWT (creates rider profile for role=rider) |
| POST | `/auth/login` | none | JWT |
| GET | `/auth/me` | JWT | current user |
| POST | `/orders` | JWT | create order (`Idempotency-Key` header) |
| POST | `/orders/:id/status` | JWT/role | state-machine transition |
| GET | `/orders/:id` | JWT/ownership | get order |
| GET | `/orders/:id/track` | JWT/ownership | SSE live rider location + ETA |
| POST | `/riders/:id/location` | JWT/ownership | ingest ping (every 5s) |
| GET | `/riders/:id/offers` | JWT/ownership | pending offers |
| POST | `/riders/:id/offers/:offerId/accept` | rider | accept offer (30s window) |
| POST | `/payments/webhook` | signature | HMAC-verified, idempotent webhook |
| POST | `/support/ask` | JWT | grounded AI support (never invents status) |
| POST | `/eval/actors` | `ENABLE_EVAL=1` | test actor seeding |

Error shape everywhere: `{"error", "message", "detail"}`.

State machine: `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED`; `PLACED/ACCEPTED/READY -> CANCELLED`. `ACCEPTED` requires `paid=True`. Cancelling rejects live offers and frees rider slots; expired offers return order to READY and release rider slot.

### Security checklist (preserve verbatim)
- JWT secret env-provided, never in code.
- Passwords bcrypt, never plaintext.
- `hmac.compare_digest` for webhook signature (constant-time).
- Raw body verified before parsing.
- Replay window 300s on webhook timestamp.
- `Idempotency-Key` on order creation; `provider_event_id` unique on payments.
- Role checks on every mutating endpoint; ownership checks on rider/order access.
- Error format `{error, message, detail}` — no stack traces leaked.
- AI support reads status from DB/history only; never invents.

---

## 14. Self-check: break it before you claim mastery

1. Comment out `release_rider_capacity` → verify capacity never drops below 1 after delivery.
2. Remove `status='pending' AND expires_at > now()` in accept → verify late accepts succeed (they shouldn't).
3. Remove `order.paid` check in `accept_offer` → verify an unpaid order gets accepted (it shouldn't).
4. Run 20 concurrent `create_offers` on one READY order → verify exactly one offer.
5. Hit webhook with forged signature → 401. Replay old timestamp → 401.

If any "shouldn't" actually does, you found a bug — fix it in the shared function, add a test, re-run everything.

