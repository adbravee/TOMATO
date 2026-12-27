# Tomato Live — Order Dispatch + Live-Tracking Backend

Customers place orders. Restaurants mark them ready. The dispatch worker offers a ready order to the nearest available rider within a 30-second accept window. **No order goes to two riders; no rider exceeds capacity.** Customers track their order live (SSE) with rider location and ETA. A mock payment provider sends signed webhooks; an order is accepted only after payment succeeds. AI support answers only from real DB data — never invents status.

## 1. What this is

TOMATO is a minimal, production-shaped backend for a food/grocery dispatch marketplace. It is a single deployable: a FastAPI HTTP API plus a standalone dispatch worker process, backed by Postgres (prod) / SQLite (dev) and Redis (GEO index, dispatch queue, offline TTL).

The code is written to be read end to end: few files, stdlib where possible, no speculative abstractions. Concurrency safety lives in shared functions (not duplicated per caller), so one guard protects every path.

```
customers                  restaurants                  riders
   |                          |                            |
   |-- place order ------------->|                            |
   |   (PLACED, idempotent key)  |                            |
   |                          |-- mark ACCEPTED ----------->|
   |                          |           (requires paid)   |
   |                          |-- mark READY -------------->|
   |   <----------- dispatch offer ------------              |
   |   (nearest rider, 30s window)                           |
   |                          |                              |
   |                         rider accepts                   |
   |   <---------------------------------------------------- |
   |   rider location pings (SSE broadcast + ETA)            |
   |   ---------------------------------------------------> |
   |                          |                             |
   |   <-- payment webhook (HMAC, idempotent) -->            |
   |                          |                             |
   |-- PICKED_UP --> DELIVERED                                |
   |   capacity released, slot freed                          |
```

## 2. Stack and why

| Layer | Choice | Why (decision + tradeoff) |
|-------|--------|---------------------------|
| Language | Python 3.13 | Already installed; one language to learn end to end. Slightly slower than Go/Rust, irrelevant at this scale. |
| API framework | FastAPI | Auto OpenAPI at `/docs`, WebSocket, SSE via `StreamingResponse`, one dependency. Cost: framework lock-in (accepted). |
| DB dev | SQLite via SQLModel | Zero server, same code path as Postgres. Tradeoff: `FOR UPDATE SKIP LOCKED` is a no-op in SQLite, so the partial unique index is the concurrency backstop. |
| DB prod | PostgreSQL | Native `FOR UPDATE SKIP LOCKED` row locking for dispatch safety. Cost: needs a managed Postgres in prod (Neon/Supabase). |
| Location + queue | Redis | `GEOADD`/`GEORADIUS` nearest rider O(log N); `BLPOP` dispatch queue; TTL offline detection. Cost: one extra infra piece; in-memory `FakeRedis` fallback keeps dev runnable without it. |
| Auth | python-jose + passlib | JWT HS256 + bcrypt. Cost: two deps instead of stdlib-only; justified (no stdlib JWT/bcrypt). |
| Tests | pytest + httpx + pytest-asyncio | Race tests for dispatch. |
| Migrations | Alembic | Schema versioning; `upgrade head` creates tables + partial unique index. |
| Simulator | Python script | 200 orders, 100 moving riders, end-to-end. |

**Alternative considered:** stdlib `http.server` + `sqlite3` + `hmac` + `json`. Slower to build, more code to explain, no OpenAPI. Rejected in favor of FastAPI.

## 3. Data model

Tables (from `app/models/`):

| Table | Columns | Purpose |
|-------|---------|---------|
| `users` | id PK, email unique, password_hash, role(customer\|restaurant\|rider\|admin), created_at | Auth subjects |
| `orders` | id PK, customer_id, restaurant_id, rider_id (nullable), status, total, restaurant_lat/lng, idempotency_key unique, paid, timestamps | Core order entity + state machine |
| `order_status_history` | id PK, order_id, status, changed_at | Audit trail — AI support reads only this, never invents status |
| `riders` | id PK, user_id unique, capacity (default 2), current_load, status(online\|offline\|busy), last_seen, lat, lng | Rider fleet + capacity |
| `rider_locations` | id PK, rider_id, lat, lng, ts | Append-only location history; Redis GEO is the fast live view |
| `offers` | id PK, order_id, rider_id, status(pending\|accepted\|expired\|rejected), created_at, expires_at | 30-second dispatch offers |
| `payment_events` | id PK, provider_event_id unique, order_id, type, amount, processed_at | Idempotent webhook processing |

**State machine** (legal transitions only):

```mermaid
stateDiagram-v2
    [*] --> PLACED
    PLACED --> ACCEPTED : restaurant, paid=true
    PLACED --> CANCELLED : customer/restaurant/admin
    ACCEPTED --> READY : restaurant
    ACCEPTED --> CANCELLED
    READY --> PICKED_UP : rider
    READY --> CANCELLED
    PICKED_UP --> DELIVERED : rider
    DELIVERED --> [*]
    CANCELLED --> [*]

    note right of PLACED: payment must succeed before ACCEPTED
    note right of CANCELLED: rejects live offers, frees rider capacity
```

- `ACCEPTED` requires `paid == True` (payment webhook sets it).
- Cancellation allowed from PLACED / ACCEPTED / READY only; rejects live offers and frees capacity.
- Expired offers return the order to `READY` and release the rider slot.

## 4. API contract (prefix `/api`)

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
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
| POST | `/eval/actors` | ENABLE_EVAL=1 | test actor seeding |
| GET | `/health` | none | health check |

Error shape everywhere: `{"error", "message", "detail"}`.

Auth: JWT in `Authorization: Bearer <token>`. Roles enforced by dependency (`RequireCustomer`, `RequireRestaurant`, `RequireRider`, `RequireAdmin`). Ownership checks on rider/order access.

## 5. Core algorithms (M1–M7)

### M1 — Auth & validation
- `security.py`: `create_access_token(subject, role)` signs JWT `{sub, role, iat, exp}` with HS256 + `JWT_SECRET`; `decode_token` verifies signature + expiry (401 on failure). `get_current_user` extracts the Bearer token. `require_role(roles)` 403s on mismatch.
- Passwords hashed with bcrypt (`passlib`), never plaintext.
- `validation.py`: shared validators — non-empty fields, email regex, positive totals, lat/lng range [-90,90]/[-180,180].
- One error format (`AppError` → `{error, message, detail}`); no stack traces leaked to clients.

### M2 — Order state machine + idempotency
- `ALLOWED_TRANSITIONS` map in `orders.py`. `transition_order_status` rejects illegal moves with 409.
- `ACCEPTED` gated on `order.paid`. Role enforcement: restaurants can't set PICKED_UP/DELIVERED; riders can't set ACCEPTED/READY; riders only touch their own orders (`order.rider_id == user sub`).
- Idempotent creation: `POST /orders` with `Idempotency-Key` header. On retry with the same key, return the stored response instead of duplicating. Redis stores key→response (TTL 24h). Concurrent same-key race: `IntegrityError` catch returns the order another request won — exactly one order, no 500.

### M3 — Rider locations
- `POST /riders/:id/location`: append to `rider_locations` (Postgres); write Redis GEO `GEOADD riders:pos <lng> <lat> <rider_id>`; set `rider:<id>:seen` TTL 60s; update `rider.lat/lng/last_seen`, status=online.
- Offline: `now() - last_seen > 60s` → dropped from dispatch. Redis TTL expires the seen key.
- Broadcast live location + ETA to the rider's active orders (SSE).

### M4 — Dispatch (concurrency-safe, the core)
Worker pops `READY` orders from Redis queue (`BLPOP dispatch:queue`). For each, inside one transaction:

```mermaid
flowchart TD
    A[Worker BLPOP dispatch:queue] --> B[SELECT order FOR UPDATE SKIP LOCKED]
    B --> C{status == READY?}
    C -->|no| A
    C -->|yes| D[No existing pending offer?]
    D -->|no| A
    D -->|yes| E[Find nearest online rider under capacity]
    E --> F["Conditional capacity increment\ncurrent_load < capacity"]
    F --> G{slot claimed?}
    G -->|no| E[try next rider]
    G -->|yes| H["INSERT pending offer expires_at=now()+30s"]
    H --> I[COMMIT]
    I --> A

    style E fill:#e1f5fe
    style H fill:#fff9c4
```

1. Lock order row (`FOR UPDATE SKIP LOCKED` on Postgres; SQLite ignores it — unique index is the backstop).
2. Check no existing `pending` offer for this order (DB partial unique index `uq_offers_order_pending` is the ceiling; in-transaction check is first line of defense).
3. Find nearest online rider under capacity via Redis `GEORADIUS` (fast path), DB haversine scan fallback.
4. Atomic capacity guard: `UPDATE riders SET current_load = current_load + 1 WHERE id=? AND current_load < capacity`. Affected 0 = full → try next rider.
5. `INSERT offer (pending, expires_at=now()+30s)`, commit. One offer per order.
6. Optional batching: offer a second nearby READY, paid order to a rider with remaining capacity (`batch_enabled`, `batch_max_orders`, `batch_max_distance_m`).
7. Surge-aware radius: when ready orders / available riders > `surge_threshold` (2.0), widen search radius (`surge_radius_multiplier` 2.0×, 50 km → 100 km) so no ready order starves.
8. 30s expiry ticker flips stale pending offers to `expired`, order back to `READY`, re-enqueued, rider slot released.

**Double assignment is impossible** (3 layers):
1. Order row lock (`FOR UPDATE`) inside the dispatch transaction — two workers can't hold the same row; the second `SKIP LOCKED`s it.
2. DB partial unique index: at most one `pending` offer per order (`IntegrityError` catch).
3. Offer accept is atomic: `UPDATE offers SET status='accepted' WHERE id=? AND status='pending' AND expires_at > now()`; 0 rows affected = 410 (expired) / 409 (conflict).

### M5 — Live tracking (SSE)
`GET /orders/:id/track` → `text/event-stream`. `ConnectionManager` holds an `asyncio.Queue` per `order_id`. On connect, send a snapshot; loop `queue.get()` and yield `data: ...\n\n`. On disconnect, `CancelledError` → `disconnect`.

`publish_tracking(order_id, event)` → Redis publish (multi-instance bridge) + `manager.broadcast` (in-process queue push). Rider location pings broadcast to each of the rider's active orders with `rider_location` event + ETA (haversine distance / 4.17 m/s ≈ 15 km/h).

**SSE vs WebSocket:** SSE chosen because tracking is server→client only, works over plain HTTP, auto-reconnects, and needs no bi-directional framing. Tradeoff: unidirectional only (fine here), HTTP connection per subscriber.

Behind multiple app instances, SSE manager is in-process; add a Redis pub/sub subscriber per instance forwarding to the local manager (otherwise a customer on instance A won't see a broadcast from instance B).

### M6 — Payment webhook
`POST /payments/webhook` (no auth — signature verified instead):

1. Read **raw body** (not parsed JSON) — signature covers exact bytes; parsing can alter them.
2. Header `X-Signature: t=<unix seconds>,v1=<hex>`.
3. Compute `HMAC-SHA256(secret, f"{t}.{raw_body}")`; compare with `hmac.compare_digest` (constant-time → timing-attack safe).
4. Replay guard: reject if `|now - t| > 300s`.
5. Idempotent: `INSERT INTO payment_events (provider_event_id, ...)` on conflict do nothing; already processed → 200.
6. On `payment.succeeded` + new event: `order.paid = True`; if order is `READY`, enqueue dispatch.

Secret per env: `WEBHOOK_SECRET` (`whsec_aiopen_r2_test` in dev/example), never hardcoded.

```mermaid
flowchart TD
    A[POST /payments/webhook raw body] --> B[Parse X-Signature t,v1]
    B --> C{Replay: now - t > 300s?}
    C -->|yes| D[401 reject]
    C -->|no| E["HMAC-SHA256(secret, t.+raw body)"]
    E --> F{compare_digest == v1?}
    F -->|no| G[401 forged signature]
    F -->|yes| H[payment_events.provider_event_id unique?]
    H -->|already| I[200 already processed]
    H -->|new| J[INSERT payment_event]
    J --> K{type == payment.succeeded?}
    K -->|yes| L["order.paid = True; enqueue dispatch if READY"]
    K -->|no| M[commit only]
    L --> N[200 ok]
    M --> N
    style G fill:#ffcdd2
    style I fill:#c8e6c9
    style N fill:#c8e6c9
```

### M7 — AI support
`POST /support/ask {question, order_id?}`. Tools: `get_order`, `get_rider_location`, `get_status_history` — all read real DB rows only. System prompt: answer only from tool output; say "unknown" if data missing; never invent status.

Delay classifier: no offer accepted → "rider not assigned"; rider offline > 60s → "rider offline"; restaurant not READY → "restaurant delayed"; in transit but slow → "traffic/route". Returns classification + grounded answer.

## 6. Concurrency & correctness invariants

| Invariant | Mechanism |
|-----------|-----------|
| No double assignment | Row lock `FOR UPDATE SKIP LOCKED` + partial unique index + atomic accept claim |
| No capacity overrun | Conditional increment `current_load < capacity`; released on DELIVERED/CANCELLED/expiry |
| Payment before accept | `transition_order_status` checks `order.paid` for ACCEPTED; `accept_offer` checks `order.paid` before mutating |
| Idempotency everywhere | Order creation (`Idempotency-Key`), payment (`provider_event_id` unique), accept (atomic pending-claim) |
| No status invention | AI support reads DB + `order_status_history` only |
| No 500 on idempotency race | `IntegrityError` catch returns the order another request won |

## 7. Decisions & tradeoffs (summary)

| Decision | Chosen | Rejected / alternative | Reason |
|----------|--------|----------------------|--------|
| Framework | FastAPI | stdlib `http.server` | Auto OpenAPI, SSE, WebSocket; less code |
| DB dev | SQLite | Postgres locally | Zero server; same code path |
| DB prod | PostgreSQL | SQLite | `FOR UPDATE SKIP LOCKED` native row locking |
| Location index | Redis GEO | Postgres haversine scan only | O(log N) nearest; DB scan is fallback |
| Dispatch worker | Separate process | Inside HTTP request | Never blocks request; inline mode for single-container deploys |
| Concurrency guard | `FOR UPDATE SKIP LOCKED` | Application mutex | DB-native, scales across workers |
| Offer uniqueness | Partial unique index | Application check only | Index is the ceiling; check is first defense |
| Tracking | SSE | WebSocket | Server→client only, simple HTTP, auto-reconnect |
| ETA | Haversine / 15 km/h | OSRM routing | Zero extra dep; "sensible default" flagged as naive |
| Rate limit | Fixed-window per IP | Token bucket / Redis Lua | Simplest correct-enough; 120/min |
| Dev fallback | FakeRedis | Require Redis | Run tests/dev without a Redis server |

Deliberate simplifications (known ceilings, marked in code where they matter):
- ETA is straight-line haversine / 4.17 m ≈ 15 km/h, not route-aware. Upgrade: integrate OSRM/Google Matrix when ETA accuracy matters.
- `ConnectionManager` is in-process. Upgrade: Redis pub/sub subscriber per instance for multi-instance SSE.
- Rate limiter is fixed-window (can burst at window edges). Upgrade: token bucket / Redis Lua when measured.
- `create_offers` DB fallback scans all online riders (O(n)). Fine for hundreds; GEO-first is the fast path for thousands.
- Inline dispatch worker (`INLINE_DISPATCH_WORKER=1`) for single-container free tiers; spins down with the service on Render free tier — fine for a demo, not 24/7 ops.

## 8. Run locally

Prerequisites:
```bash
pip install -r requirements.txt
cp .env.example .env      # set JWT_SECRET; never hardcode it
alembic upgrade head      # tables + partial unique index (one pending offer per order)
```

Dev `.env` points `DATABASE_URL` at SQLite and `WEBHOOK_SECRET=whsec_aiopen_r2_test`. Redis is optional in dev — the app falls back to an in-memory substitute, but server and worker share queue/GEO only through a real Redis, so multi-process/dev-e2e needs Redis.

Terminal 1 — API:
```bash
uvicorn app.main:app --reload --port 8000
```

Terminal 2 — dispatch worker (required separate process; never inside the HTTP request):
```bash
python app/worker/dispatch_worker.py
```

Open `http://localhost:8000/docs`.

### Docker (postgres + redis + app + worker)
```bash
docker compose up   # app runs migrations on start
```

## 9. Tests

```bash
pytest tests/            # incl. dispatch race/capacity/expiry/unpaid-accept/e2e
```

Run 3+ times to rule out shared-state pollution between modules (FakeRedis is process-wide; test modules use private DBs).

## 10. Simulator (end-to-end load; needs real Redis + Postgres)

```bash
docker compose up -d postgres redis
# run API + worker, then:
TOMATO_BASE_URL=http://localhost:8000 python scripts/simulate.py --orders 200 --riders 100
```

Registers 100 riders / 200 customers, pays every order via a signed webhook, restaurants mark orders READY, riders accept offers and deliver — asserts every order ends `DELIVERED`.

## 11. Security checklist

- [ ] JWT secret is env-provided, never in code.
- [ ] Passwords bcrypt, never plaintext.
- [ ] `hmac.compare_digest` for webhook signature (constant-time).
- [ ] Raw body verified before parsing (signature covers exact bytes).
- [ ] Replay window 300s on webhook timestamp.
- [ ] `Idempotency-Key` on order creation; `provider_event_id` unique on payments.
- [ ] Role checks on every mutating endpoint; ownership checks on rider/order access.
- [ ] Error format `{error, message, detail}` — no stack traces leaked.
- [ ] AI support reads status from DB/history only; never invents.
- [ ] `.env` is in `.gitignore` — never committed.

## 12. Deploy free, today

The deployable unit is two processes (app + worker) plus Postgres and Redis.

| Piece | Free option |
|-------|-------------|
| App (web service) | Render free tier (`*.onrender.com`) |
| Postgres | Neon or Supabase free tier |
| Redis | Upstash free tier |

Render steps:
1. Push this repo to GitHub (`https://github.com/adbravee/TOMATO`).
2. Render → New → Web Service, connect the repo.
3. Build command: `pip install -r requirements.txt && alembic upgrade head`
4. Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
5. Render env vars: `DATABASE_URL` (Neon/Supabase Postgres), `REDIS_URL` (Upstash, `rediss://`), `JWT_SECRET` (random strong string), `WEBHOOK_SECRET=whsec_aiopen_r2_test`, `INLINE_DISPATCH_WORKER=1` (single-container free tier; no separate worker service), `ENABLE_EVAL=1` only if you need `/api/eval/actors`.
6. Deploy. Open `https://<service>.onrender.com/docs` and `/health`.

Notes: Render free services spin down after ~15 min of inactivity (cold start on first request); the in-process worker spins down with it — fine for a demo, not 24/7 delivery ops. For always-on, run `docker compose` on any $5–10/mo VM (Hetzner, AWS EC2 free tier) with Postgres + Redis on the same box.

## 13. What is excluded from the repo (`.gitignore`)

Nothing secret or local is pushed:

- `.env` — contains `JWT_SECRET` and `WEBHOOK_SECRET`; template is `.env.example` (no real secrets).
- `*.pyc`, `__pycache__/` — Python bytecode.
- `*.db`, `tomato.db`, `test_*.tomato.db` — dev/test SQLite databases; recreated via `alembic upgrade head`.
- `.pytest_cache/`, `.coverage/` — test cache.
- `.idea/`, `.vscode/` — editor metadata.
- `.DS_Store`, `Thumbs.db` — OS metadata.
- `dist/`, `build/`, `*.egg-info/` — build artifacts.

## 14. Self-check: break it before you claim mastery

1. Comment out `release_rider_capacity` → verify capacity never drops below 1 after delivery.
2. Remove `status='pending' AND expires_at > now()` in accept → verify late accepts succeed (they shouldn't).
3. Remove `order.paid` check in `accept_offer` → verify an unpaid order gets accepted (it shouldn't).
4. Run 20 concurrent `create_offers` on one READY order → verify exactly one offer.
5. Hit the webhook with a forged signature → 401. Replay an old timestamp → 401.

If any "shouldn't" actually does, you found a bug — fix it in the shared function, add a test, re-run everything.

---

Built per `PLAN.md` (phases 1–12 complete). Stack: Python 3.13, FastAPI, SQLModel, Redis, JWT, pytest. One deployable, clear modules, stdlib-leaning where possible. See `architecture.md` for the full design, every decision, and tradeoffs.
