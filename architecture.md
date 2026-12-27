# TOMATO Architecture — Order Dispatch + Live-Tracking Backend

## 1. System overview

TOMATO is a minimal, production-shaped backend for a food/grocery dispatch marketplace. One deployable: a FastAPI HTTP API plus a standalone dispatch worker process. Postgres (prod) / SQLite (dev) for relational state; Redis for the rider GEO index, dispatch queue, and offline TTL.

Customers place orders → restaurants mark them ready → the dispatch worker offers the ready order to the nearest available rider within a 30-second accept window → riders accept and deliver → customers track live (SSE) with rider location and ETA. Payment must succeed before an order is accepted; a mock provider sends HMAC-signed webhooks. AI support answers only from real DB data — never invents status.

## 2. Component diagram

```mermaid
flowchart TD
    subgraph Client["Client layer"]
        CUSTOMER[Customer app]
        RESTAURANT[Restaurant app]
        RIDER[Rider app]
    end

    subgraph API["FastAPI API (uvicorn, :8000)"]
        AUTH[auth: register/login/me]
        ORDERS[orders: create/status/get/track]
        RIDERS[riders: location/offers/accept]
        PAYMENTS[payments: webhook]
        SUPPORT[support: ask]
        EVAL[eval: actors]
        RATE[rate-limit middleware 120/min]
        CORS[CORS middleware]
        ERR["error handler {error,message,detail}"]
    end

    subgraph Services["app/services"]
        DISPATCH[dispatch: offers, accept, expiry, capacity, batch, surge]
        TRACKING[tracking: SSE manager, Redis pub/sub, haversine ETA]
    end

    subgraph Worker["app/worker (standalone process)"]
        WORKER[dispatch_worker: BLPOP queue → create_offers → expire_offers ticker]
    end

    subgraph DB["Postgres (prod) / SQLite (dev)"]
        USERS[(users)]
        ORDERS[(orders)]
        RIDERS[(riders)]
        OFFERS[(offers)]
        PAYMENTS[(payment_events)]
        LOCATIONS[(rider_locations)]
        HISTORY[(order_status_history)]
    end

    subgraph Redis["Redis"]
        GEO[GEO riders:pos nearest rider]
        QUEUE[LIST dispatch:queue]
        IDEMP[STR idempotency keys]
        SEEN["STR rider:<id>:seen TTL 60s"]
        PUBSUB[CHANNEL order:tracking:*:*]
    end

    CUSTOMER --> API
    RESTAURANT --> API
    RIDER --> API
    API --> AUTH & ORDERS & RIDERS & PAYMENTS & SUPPORT & EVAL
    API --> RATE
    ORDERS --> DISPATCH
    ORDERS --> TRACKING
    RIDERS --> DISPATCH
    RIDERS --> TRACKING
    PAYMENTS --> DISPATCH
    DISPATCH --> DB
    DISPATCH --> Redis
    TRACKING --> Redis
    TRACKING --> DB
    WORKER --> DB
    WORKER --> Redis
    API -.->|INLINE_DISPATCH_WORKER=1| WORKER

    style API fill:#e1f5fe
    style Worker fill:#fff9c4
    style DB fill:#e8f5e9
    style Redis fill:#f3e5f5
```

## 3. Deployment diagram

```mermaid
flowchart LR
    subgraph Dev["Local dev (single host)"]
        DEV_API[uvicorn app.main:app :8000]
        DEV_WORKER[python app/worker/dispatch_worker.py]
        DEV_DB[SQLite tomato.db]
        DEV_REDIS[Redis localhost:6379 optional]
    end

    subgraph Docker["docker compose (prod-ish)"]
        PG[postgres:15-alpine :5432]
        REDIS[redis:7-alpine :6379]
        APP["app container :8000\nalembic upgrade head + uvicorn"]
        WRK["worker container\napp/worker/dispatch_worker.py"]
    end

    subgraph Cloud["Render free tier (single container)"]
        RENDER[Render web service *.onrender.com]
        NEON[Neon / Supabase Postgres]
        UPSTASH[Upstash Redis rediss://]
    end

    DEV_API --> DEV_DB
    DEV_API --> DEV_REDIS
    DEV_WORKER --> DEV_DB
    DEV_WORKER --> DEV_REDIS

    APP --> PG
    APP --> REDIS
    WRK --> PG
    WRK --> REDIS

    RENDER --> NEON
    RENDER --> UPSTASH
    RENDER -.->|INLINE_DISPATCH_WORKER=1| RENDER_W[inline worker thread]
```

### Process model (two options)

| Mode | App | Worker | When |
|------|-----|--------|------|
| Standalone (docker-compose) | `uvicorn app.main:app` | `python app/worker/dispatch_worker.py` | Recommended; queue+GEO shared via real Redis |
| Inline (Render free tier) | `uvicorn` + daemon thread | same thread, `INLINE_DISPATCH_WORKER=1` | Single-container free deploys; spins down with the service |

The worker must run as a **separate process** in production so it never blocks HTTP requests and can be scaled independently. Inline mode is a deliberate simplification for single-container free tiers (see §10 tradeoffs).

## 4. Data model (ER)

```mermaid
erDiagram
    users ||--o{ orders : places
    users ||--o{ riders : owns profile
    riders }o--|| users : user
    riders ||--o{ offers : receives
    riders ||--o{ rider_locations : reports
    orders ||--o{ offers : gets
    orders ||--o{ order_status_history : transitions
    orders ||--o{ payment_events : pays
    restaurants }o--|| users : is
    customers }o--|| users : is
    admins }o--|| users : is

    users {
        string id PK
        string email UK
        string password_hash
        string role
        datetime created_at
    }
    orders {
        string id PK
        string customer_id FK
        string restaurant_id FK
        string rider_id FK
        string status
        float total
        float restaurant_lat
        float restaurant_lng
        string idempotency_key UK
        boolean paid
        datetime created_at
        datetime updated_at
        datetime delivered_at
    }
    order_status_history {
        string id PK
        string order_id FK
        string status
        datetime changed_at
    }
    riders {
        string id PK
        string user_id UK FK
        int capacity
        int current_load
        string status
        datetime last_seen
        float lat
        float lng
    }
    rider_locations {
        string id PK
        string rider_id FK
        float lat
        float lng
        datetime ts
    }
    offers {
        string id PK
        string order_id FK
        string rider_id FK
        string status
        datetime created_at
        datetime expires_at
    }
    payment_events {
        string id PK
        string provider_event_id UK
        string order_id FK
        string type
        float amount
        datetime processed_at
    }
```

## 5. Order state machine

```mermaid
stateDiagram-v2
    [*] --> PLACED
    PLACED --> ACCEPTED : restaurant + paid=true
    PLACED --> CANCELLED
    ACCEPTED --> READY : restaurant
    ACCEPTED --> CANCELLED
    READY --> PICKED_UP : rider
    READY --> CANCELLED
    READY --> READY : offer expired, re-dispatch
    PICKED_UP --> DELIVERED : rider
    DELIVERED --> [*]
    CANCELLED --> [*]

    note right of PLACED: payment.succeeded webhook sets paid=true
    note right of CANCELLED: rejects live offers, frees rider capacity slots
    note right of READY: dispatch worker offers to nearest rider
```

- `ACCEPTED` requires `paid == True`.
- Cancellation allowed from PLACED / ACCEPTED / READY only.

## 6. Key flow diagrams

### 6.1 Place order (idempotent)

```mermaid
flowchart TD
    A[POST /api/orders Idempotency-Key] --> B{idempotency key in Redis?}
    B -->|yes| C[return stored response, no duplicate]
    B -->|no| D["insert Order PLACED + history row"]
    D --> E{IntegrityError on idempotency_key?}
    E -->|yes| F[return order another request won]
    E -->|no| G[store key→response in Redis TTL 24h]
    F --> H[201 OrderOut]
    G --> H
    C --> H
```

### 6.2 Dispatch (concurrency-safe)

```mermaid
flowchart TD
    A[Worker BLPOP dispatch:queue blocks 5s] --> B[SELECT order FOR UPDATE SKIP LOCKED]
    B --> C{status == READY?}
    C -->|no| A
    C -->|yes| D[existing pending offer for order?]
    D -->|yes| A
    D -->|no| E[nearest rider: GEORADIUS then DB haversine fallback]
    E --> F["conditional UPDATE current_load+1 WHERE < capacity"]
    F --> G{slot claimed?}
    G -->|no| E[next rider]
    G -->|yes| H["INSERT pending offer expires_at=now+30s"]
    H --> I[COMMIT]
    I --> A
    H --> J[optional batch: 2nd nearby READY paid order]
    style E fill:#e1f5fe
    style F fill:#fff9c4
    style H fill:#c8e6c9
```

### 6.3 Offer accept (atomic claim)

```mermaid
flowchart TD
    A[POST /riders/:id/offers/:offerId/accept] --> B[SELECT offer FOR UPDATE]
    B --> C{offer exists?}
    C -->|no| D[404 offer not found]
    C -->|yes| E{offer.rider_id == request rider?}
    E -->|no| F[403 not for this rider]
    E -->|yes| G{offer.status == pending?}
    G -->|no| H[409 already handled]
    G -->|yes| I{expires_at > now?}
    I -->|no| J[mark expired → 410 gone]
    I -->|yes| K{order.paid?}
    K -->|no| L[409 payment required]
    K -->|yes| M{order.status PLACED or READY?}
    M -->|no| N[409 not open for dispatch]
    M -->|yes| O["offer.status=accepted; order.rider_id=rider; status ACCEPTED if PLACED"]
    O --> P["COMMIT + broadcast rider_assigned"]
    O --> Q[200 accepted]
    style J fill:#ffcdd2
    style L fill:#ffcdd2
    style N fill:#ffcdd2
    style Q fill:#c8e6c9
```

### 6.4 Payment webhook (HMAC + idempotent)

```mermaid
flowchart TD
    A[POST /payments/webhook raw body] --> B[parse X-Signature t,v1]
    B --> C{now - t > 300s?}
    C -->|yes| D[401 replay]
    C -->|no| E["HMAC-SHA256(secret, t.+raw)"]
    E --> F{compare_digest == v1?}
    F -->|no| G[401 forgery]
    F -->|yes| H[provider_event_id unique?]
    H -->|already| I[200 already processed]
    H -->|yes| J[INSERT payment_event]
    J --> K{type == payment.succeeded?}
    K -->|yes| L["order.paid=true; enqueue dispatch if READY"]
    K -->|no| M[commit]
    L --> N[200 ok]
    M --> N
    style G fill:#ffcdd2
    style I fill:#c8e6c9
    style N fill:#c8e6c9
```

### 6.5 Live tracking SSE

```mermaid
sequenceDiagram
    participant C as Customer
    participant A as API
    participant M as ConnectionManager
    participant R as Redis
    participant W as Worker/Dispatch

    C->>A: GET /orders/:id/track (SSE)
    A->>M: connect(order_id) → queue
    M-->>C: data: snapshot
    W->>R: publish order:tracking:order_id
    R->>M: broadcast event
    M->>C: data: rider_location + ETA
    C->>A: disconnect (close tab)
    A->>M: disconnect(order_id, queue)
```

### 6.6 Rider location ingest

```mermaid
flowchart TD
    A["POST /riders/:id/location JWT+ownership"] --> B[insert rider_locations row]
    B --> C[GEOADD riders:pos lng lat rider_id]
    C --> D["SET rider:<id>:seen TTL 60s"]
    D --> E["update rider lat/lng/last_seen status=online"]
    E --> F["broadcast rider_location + ETA to rider's active orders"]
    F --> G[200 ok]
```

## 7. Module map (every file, what it owns)

| File | Responsibility |
|------|----------------|
| `app/main.py` | App factory, CORS, rate-limit middleware, error handler, routers, `/health`, inline worker thread |
| `app/core/config.py` | Env-driven settings (`pydantic-settings`), `lru_cache` |
| `app/core/security.py` | JWT issue/verify (HS256), bcrypt hash, `get_current_user`, `require_role` |
| `app/core/errors.py` | One error shape: `{error, message, detail}` |
| `app/core/validation.py` | Shared validators: non-empty, email, positive, lat/lng |
| `app/core/idempotency.py` | Redis-backed idempotency-key store (get/setex, TTL 24h) |
| `app/core/redis_client.py` | Real Redis if reachable, else shared in-memory `FakeRedis` for dev |
| `app/core/rate_limit.py` | Fixed-window counter per client IP in Redis |
| `app/api/deps.py` | `DbSession`, `CurrentUser`, role dependencies |
| `app/db/session.py` | SQLAlchemy engine, `SessionLocal`, `get_db` (one session per request) |
| `app/models/user.py` | `users` table |
| `app/models/order.py` | `orders` table + state |
| `app/models/rider.py` | `riders` table (capacity, load, status) |
| `app/models/location.py` | `rider_locations` table (append-only history) |
| `app/models/offer.py` | `offers` table (30s pending offers) |
| `app/models/payment.py` | `payment_events` table (idempotent webhooks) |
| `app/models/status_history.py` | `order_status_history` audit table |
| `app/schemas/*.py` | Pydantic request/response shapes |
| `app/api/v1/endpoints/auth.py` | register, login, me |
| `app/api/v1/endpoints/orders.py` | create (idempotent), status transition (state machine), get, SSE track |
| `app/api/v1/endpoints/riders.py` | location ingest, offers list, accept delegate |
| `app/api/v1/endpoints/payments.py` | HMAC webhook, idempotent processing |
| `app/api/v1/endpoints/support.py` | grounded AI support |
| `app/api/v1/endpoints/eval.py` | actor seeding (ENABLE_EVAL=1) |
| `app/services/dispatch.py` | nearest-rider offers, atomic accept, expiry, capacity guard, batching, surge |
| `app/services/tracking.py` | SSE `ConnectionManager`, Redis pub/sub, haversine, ETA |
| `app/worker/dispatch_worker.py` | Standalone queue loop: pop → dispatch → expiry ticker |
| `scripts/simulate.py` | End-to-end load simulator (200 orders, 100 riders) |
| `alembic/versions/*.py` | Migrations: initial schema + pending-offer uniqueness index |
| `tests/` | pytest: auth/CRUD/idempotency/webhook + dispatch race/capacity/expiry |
| `Dockerfile`, `docker-compose.yml` | Container build + local stack |

## 8. Decision log & tradeoffs

### D1 — Framework: FastAPI (chosen) vs stdlib `http.server` (rejected)
**Why:** Auto OpenAPI at `/docs`, SSE via `StreamingResponse`, WebSocket, one dependency, less code to write and review.  
**Tradeoff:** Framework lock-in; accepted — the alternative is more hand-written code for no benefit at this scale.

### D2 — DB dev: SQLite vs prod: PostgreSQL
**Why:** SQLite needs zero server and shares the SQLModel code path with Postgres.  
**Tradeoff:** `FOR UPDATE SKIP LOCKED` is a no-op in SQLite, so dispatch safety in dev rests on the partial unique index `uq_offers_order_pending` (the ceiling) plus the in-transaction check (first line of defense). Postgres in prod provides native row locking.

### D3 — Dispatch worker: separate process vs inside HTTP request
**Why:** A separate `BLPOP` loop never blocks requests and scales independently.  
**Tradeoff:** Two processes to run locally. Inline mode (`INLINE_DISPATCH_WORKER=1`) runs a daemon thread inside the app for single-container free tiers (Render). Spins down with the service — fine for a demo, not 24/7 ops.

### D4 — Location index: Redis GEO vs Postgres haversine scan only
**Why:** `GEOADD` O(log N), `GEORADIUS` bounded by radius; 5s pings × 100 riders = 20 writes/s, trivial.  
**Tradeoff:** Extra infra piece. `FakeRedis` fallback keeps dev/test runnable without Redis; DB haversine scan is the fallback for riders missing from GEO.

### D5 — Offer uniqueness: partial unique index + in-transaction check vs application check only
**Why:** Index is the ceiling (works even across processes/restarts); check is the first line of defense (cheaper error path).  
**Tradeoff:** Two layers to maintain; justified because double assignment is the costliest bug.

### D6 — Tracking: SSE vs WebSocket
**Why:** Tracking is server→client only; SSE works over plain HTTP, auto-reconnects, no bi-directional framing.  
**Tradeoff:** Unidirectional only (fine here). Manager is in-process; behind multiple instances add a Redis pub/sub subscriber per instance forwarding to the local manager.

### D7 — ETA: haversine / 4.17 m/s ≈ 15 km/h vs OSRM routing
**Why:** Zero extra dependency; "sensible default" that can be replaced.  
**Tradeoff:** Straight-line distance, not route-aware. Marked as a naive heuristic; upgrade path: OSRM/Google Matrix when ETA accuracy matters.

### D8 — Rate limit: fixed-window per IP vs token bucket
**Why:** Simplest correct-enough (120/min), one `INCR` + `EXPIRE`.  
**Tradeoff:** Can burst at window edges. Upgrade: token bucket / Redis Lua when measured.

### D9 — Dev fallback: FakeRedis vs require Redis
**Why:** Run tests and dev without a Redis server; `get_redis()` is a singleton so idempotency + GEO are shared in-process.  
**Tradeoff:** FakeRedis is per-process, so server + worker don't share queue/GEO without real Redis (multi-process deploy and simulator require real Redis).

### D10 — Error format: single `{error, message, detail}` vs per-endpoint shapes
**Why:** Clients parse one way; no stack traces leaked.  
**Tradeoff:** Less granular machine-readable codes; acceptable for this scope.

## 9. Concurrency safety (invariants)

| Invariant | Mechanism |
|-----------|-----------|
| No double assignment | Row lock `FOR UPDATE SKIP LOCKED` + partial unique index + atomic accept claim |
| No capacity overrun | Conditional `UPDATE ... WHERE current_load < capacity`; released on DELIVERED/CANCELLED/expiry |
| Payment before accept | `transition_order_status` checks `order.paid` for ACCEPTED; `accept_offer` checks `order.paid` before mutating any state |
| Idempotency everywhere | Order creation (`Idempotency-Key`), payment (`provider_event_id` unique), accept (atomic pending-claim) |
| No status invention | AI support reads DB + `order_status_history` only |
| No 500 on idempotency race | `IntegrityError` catch returns the order another request won |

Root-cause fix principle: guards live in shared functions (`dispatch.accept_offer`, `dispatch.expire_offers`, `orders.transition_order_status`), not duplicated per caller.

## 10. Scaling & production notes

- Dev = SQLite. Prod = Postgres (`FOR UPDATE SKIP LOCKED` works natively).
- Redis GEO `GEOADD` O(log N), `GEORADIUS` bounded by radius — trivial at 100s of riders.
- `rider_locations` table is append-only; archive/partition later if needed.
- SSE `ConnectionManager` is in-process; add Redis pub/sub subscriber per instance for multi-instance.
- Dispatch workers scale with `SKIP LOCKED` + unique index keeping them safe.
- `create_offers` DB fallback scans all online riders (O(n)) — fine for hundreds; GEO-first is the fast path for thousands.
- No rate-limit burst smoothing, no batching across regions, no surge pricing — add only when measured.

## 11. Known ceilings (deliberate simplifications)

| # | Ceiling | Upgrade path |
|---|---------|--------------|
| 1 | ETA = haversine / 15 km/h, not route-aware | Integrate OSRM or Google Distance Matrix |
| 2 | SSE manager in-process | Redis pub/sub subscriber per instance |
| 3 | Fixed-window rate limiter (edge bursts) | Token bucket / Redis Lua |
| 4 | `create_offers` DB fallback O(n) scan | Already GEO-first; fine for hundreds |
| 5 | Inline worker spins down on Render free tier | Separate worker service / always-on VM |
| 6 | FakeRedis per-process (no cross-process share in dev) | Real Redis for multi-process dev/e2e |

These are marked with `ponytail:` comments in code where they appear; each has a defined ceiling and upgrade path, none block the core contract.

## 12. Security model

- JWT secret env-provided, never hardcoded (`JWT_SECRET`).
- Passwords bcrypt, never plaintext.
- `hmac.compare_digest` for webhook signature (constant-time, timing-attack safe).
- Raw body verified before parsing (signature covers exact bytes).
- Replay window 300s on webhook timestamp.
- `Idempotency-Key` on order creation; `provider_event_id` unique on payments.
- Role checks on every mutating endpoint; ownership checks on rider/order access.
- Error format `{error, message, detail}` — no stack traces to clients.
- AI support reads status from DB/history only; never invents.
- `.env` in `.gitignore` — never committed; `.env.example` holds only placeholder values.

## 13. Environment variables

| Var | Dev default | Prod requirement |
|-----|-------------|------------------|
| `DATABASE_URL` | `sqlite:///./tomato.db` | Postgres (Neon/Supabase) |
| `REDIS_URL` | `redis://localhost:6379/0` | Upstash `rediss://` |
| `JWT_SECRET` | `change-me-to-a-strong-random-secret` | strong random string |
| `WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | same for mock provider |
| `ENABLE_EVAL` | `1` | only if `/api/eval/actors` needed |
| `RIDER_OFFLINE_SECONDS` | `60` | keep |
| `OFFER_TTL_SECONDS` | `30` | keep |
| `WEBHOOK_REPLAY_WINDOW_SECONDS` | `300` | keep |
| `RATE_LIMIT_REQUESTS_PER_MIN` | `120` | keep |
| `INLINE_DISPATCH_WORKER` | unset | `1` on single-container free tier |
| `SURGE_THRESHOLD` | `2.0` | tunable |
| `SURGE_RADIUS_MULTIPLIER` | `2.0` | tunable |
| `BATCH_ENABLED` | `true` | tunable |
| `BATCH_MAX_ORDERS` | `2` | tunable |
| `BATCH_MAX_DISTANCE_M` | `2000` | tunable |

## 14. Run & test

```bash
pip install -r requirements.txt
cp .env.example .env
alembic upgrade head
uvicorn app.main:app --reload --port 8000   # terminal 1
python app/worker/dispatch_worker.py         # terminal 2
pytest tests/                                 # run 3+ times
docker compose up                             # postgres + redis + app + worker
TOMATO_BASE_URL=http://localhost:8000 python scripts/simulate.py --orders 200 --riders 100
```

## 15. What is excluded from the repo

`.gitignore` keeps secrets and local junk out of the judging round:

- `.env` — real secrets (`JWT_SECRET`, `WEBHOOK_SECRET`); template is `.env.example`
- `__pycache__/`, `*.pyc` — Python bytecode
- `*.db`, `tomato.db`, `test_*.tomato.db` — dev/test SQLite databases (recreated via `alembic upgrade head`)
- `.pytest_cache/`, `.coverage/` — test cache
- `.idea/`, `.vscode/` — editor metadata
- `.DS_Store`, `Thumbs.db` — OS metadata
- `dist/`, `build/`, `*.egg-info/` — build artifacts

## 16. Self-check (break it before claiming mastery)

1. Comment out `release_rider_capacity` → capacity never drops below 1 after delivery.
2. Remove `status='pending' AND expires_at > now()` in accept → late accepts succeed (they shouldn't).
3. Remove `order.paid` check in `accept_offer` → unpaid order accepted (it shouldn't).
4. Run 20 concurrent `create_offers` on one READY order → exactly one offer.
5. Forged webhook signature → 401; replayed old timestamp → 401.

If any "shouldn't" actually does, fix it in the shared function, add a test, re-run everything.

---

Companion document: `README.md` — quick start, API contract, runbook, deploy steps. This file (`architecture.md`) holds the full design, every decision, and every tradeoff.
