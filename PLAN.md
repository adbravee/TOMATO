# Tomato Live — Backend Plan

Order dispatch and live-tracking backend. One deployable, clear modules, stdlib-leaning where possible.

## 1. What it does

Customers place orders. Restaurants mark them ready. The dispatch worker (queue-driven, never inside the HTTP request) offers a ready order to the nearest available rider within a radius. The rider has 30 seconds to accept, or the offer goes to the next rider. No order goes to two riders; no rider exceeds capacity. Customers track their order live (SSE/WebSocket) with rider location and a moving ETA. A mock payment provider sends signed webhooks; an order is accepted only after payment succeeds.

## 2. Design philosophy (senior rules applied)

- YAGNI: build exactly the required contract and M1–M7. Bonus only after core passes tests.
- Root-cause fix, not symptom: one shared lock guard instead of a guard in every caller.
- Stdlib and native first; add dependencies only for what a few lines cannot do (JWT, OpenAPI, WebSocket).
- Fewest files, shortest working diff. Boring over clever.
- One consistent error format, one auth layer, one validation layer.
- Non-trivial logic gets one small self-check (`assert`-based `__main__` or `test_*.py`).

## 3. Tech stack

| Layer | Choice | Why |
|---|---|---|
| Language | Python 3.13 | Installed, you asked to learn every line |
| API framework | FastAPI | Auto OpenAPI at /docs, WebSocket, SSE via StreamingResponse, one dependency |
| DB (dev) | SQLite via SQLModel | Zero server, same code path as Postgres |
| DB (prod) | PostgreSQL | `FOR UPDATE SKIP LOCKED` row locking for dispatch safety |
| Location + queue | Redis | GEO nearest-rider queries, pub/sub for SSE broadcast, TTL for offline detection |
| Auth | python-jose + passlib | JWT RS256/HS256, bcrypt password hashing |
| Tests | pytest + httpx + pytest-asyncio | Race tests for dispatch |
| Simulator | Python script | 200 orders, 100 moving riders |

Alternative if you want zero installs: stdlib `http.server` + `sqlite3` + `hmac` + `json`. Slower to build, more code to explain. Recommend FastAPI.

## 4. Module map

```
app/main.py            App factory, routers, middleware, /docs (auto)
app/core/config.py     Env vars: DATABASE_URL, REDIS_URL, JWT_SECRET, WEBHOOK_SECRET, ENABLE_EVAL
app/core/security.py   JWT encode/decode, password hash, role dependency
app/core/idempotency.py Idempotency-key store + replay guard
app/core/errors.py     One error format: {error, code, detail}
app/core/validation.py Shared input validators
app/db/session.py      Engine, session factory, init_db
app/models/*.py        SQLModel tables: User, Order, Rider, RiderLocation, Offer, PaymentEvent
app/schemas/*.py       Pydantic request/response shapes
app/api/deps.py        get_db, get_current_user, require_role
app/api/v1/endpoints/orders.py   POST /orders, POST /orders/:id/status, GET /orders/:id
app/api/v1/endpoints/riders.py   POST /riders/:id/location, POST /riders/:id/offers/:offerId/accept, GET /riders/:id/offers
app/api/v1/endpoints/payments.py POST /payments/webhook
app/api/v1/endpoints/support.py  POST /support/ask
app/api/v1/endpoints/eval.py     POST /eval/actors (gate behind ENABLE_EVAL)
app/services/dispatch.py   Nearest-rider math, offer creation, 30s expiry, capacity guard
app/services/location.py   Geo writes, offline detection (60s silence)
app/services/tracking.py   SSE connection manager, broadcast rider location + ETA
app/services/payments.py   HMAC verify, idempotent webhook processing
app/services/ai_support.py Tool-calling agent: get_order, get_location, get_history; classify delay
app/worker/dispatch_worker.py Queue loop: pop ready order -> dispatch -> offer -> expiry ticker
tests/                 pytest tests, incl. dispatch-race tests
simulator.py           Create 200 orders, 100 moving riders
```

## 5. Data model (tables)

- `users`: id, email, password_hash, role (customer|restaurant|rider|admin), created_at
- `orders`: id, customer_id, restaurant_id, rider_id (nullable), status, total, idempotency_key, created_at, updated_at, accepted_at, delivered_at
- `order_status_history`: id, order_id, status, changed_at (audit trail for AI support)
- `riders`: id, user_id, capacity, current_load, status (online|offline|busy), last_seen, lat, lng
- `rider_locations`: id, rider_id, lat, lng, ts (Redis GEO mirrors this for speed)
- `offers`: id, order_id, rider_id, status (pending|accepted|expired|rejected), created_at, expires_at
- `payment_events`: id, provider_event_id (unique), order_id, type, amount, processed_at (idempotency)

State machine: PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED. Cancellation allowed from PLACED/ACCEPTED/READY only. ACCEPTED requires payment succeeded.

## 6. API contract

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | /api/orders | customer | Create order (Idempotency-Key header required) |
| POST | /api/orders/:id/status | restaurant/rider/admin | Transition order status (legal transitions only) |
| GET | /api/orders/:id | customer/restaurant/rider/admin | Get order (includes id, status, total) |
| POST | /api/riders/:id/location | rider | Ingest ping (every 5s) |
| POST | /api/riders/:id/offers/:offerId/accept | rider | Accept an offer (30s window) |
| GET | /api/riders/:id/offers | rider | List pending offers |
| GET | /api/orders/:id/track | customer | SSE stream of rider location + status + ETA |
| POST | /api/payments/webhook | none (signature verified) | Mock provider webhook |
| POST | /api/support/ask | any | AI support: "where is my order?", "why late?" |
| POST | /api/eval/actors | none (ENABLE_EVAL=1) | Test hook: seed riders/restaurants/customers with tokens |
| GET | /docs | none | OpenAPI docs (auto) |

Error format (all endpoints): `{"error": "code", "message": "human", "detail": null}`.

Auth: JWT in `Authorization: Bearer <token>`. Roles enforced by dependency.

## 7. Core algorithms

### M1 Auth & validation
- `security.py`: `create_access_token(subject, role)` signs JWT; `decode_token` verifies signature + expiry; `get_current_user` extracts user; `require_role(roles)` 403 if mismatch.
- `errors.py`: every HTTPException uses the same shape.
- `validation.py`: shared validators (non-empty title/address, positive total, valid lat/lng range, status in enum).

### M2 Order state machine + idempotency
- Allowed transitions stored as map: `{PLACED: [ACCEPTED, CANCELLED], ACCEPTED: [READY, CANCELLED], READY: [PICKED_UP, CANCELLED], PICKED_UP: [DELIVERED]}`.
- Transition handler checks `current -> next` is in map; else 409.
- Idempotent order creation: on `POST /api/orders`, look up `idempotency_key`; if exists, return stored response; else create, store key+response, return.

### M3 Rider locations
- `POST /riders/:id/location`: upsert `rider_locations`; write to Redis GEO (`GEOADD riders:pos <lng> <lat> <rider_id>`); set `last_seen = now()`; TTL 60s on the GEO key or a separate `rider:<id>:seen` key.
- Offline: rider is offline when `now() - last_seen > 60s`. Query-time filter or background ticker marks `status='offline'`.

### M4 Dispatch (concurrency-safe)
- Worker pops orders with `status='READY'` using `SELECT ... WHERE status='READY' ORDER BY created_at FOR UPDATE SKIP LOCKED`. Only one worker holds a given order row.
- Inside one transaction:
  1. Lock order row.
  2. Find nearest online rider with `current_load < capacity` via Redis `GEORADIUS` + rider table check.
  3. `INSERT INTO offers (order_id, rider_id, status='pending', expires_at=now()+30s)`.
  4. `COMMIT`.
- Capacity guard: `UPDATE riders SET current_load = current_load + 1 WHERE id=? AND current_load < capacity`; affected row = 0 means full, try next rider.
- 30s expiry: background ticker flips pending offers past `expires_at` to `expired`; order returns to READY and is re-dispatched to next rider.
- Accept: `UPDATE offers SET status='accepted' WHERE id=? AND status='pending' AND expires_at > now()`; if 0 rows affected -> 409/410 (offer gone). Then set order ACCEPTED, rider busy, increment load.

This answers the walkthrough: double assignment is impossible because the order row is locked per transaction and offers are claimed atomically; late accept finds `status != pending` and is rejected.

### M5 Live tracking (SSE)
- `tracking.py`: `ConnectionManager` holds open SSE connections per `order_id`.
- Rider location write publishes to Redis channel `order:<order_id>:tracking`; manager forwards to subscribers: `{rider_id, lat, lng, status, eta_seconds, updated_at}`.
- ETA: haversine distance(order, rider) / assumed rider speed, or route-aware if you add OSRM later. Sensible default: straight-line distance / 15 km/h.
- Customer connects `GET /orders/:id/track` -> `text/event-stream`, receives events until disconnect.

### M6 Payment webhook
- Read **raw body** (not parsed JSON).
- Header `X-Signature: t=<unix seconds>,v1=<hex>`.
- Compute `HMAC-SHA256(secret, f"{t}.{raw_body}")`; compare with `hmac.compare_digest` against `v1`.
- Replay guard: reject if `|now - t| > 300s`.
- Idempotent: `INSERT INTO payment_events (provider_event_id, ...)` on conflict do nothing; if already processed, return 200.
- On `payment.succeeded` + new event: mark order paid; if order READY, dispatch worker can now offer it.

Secret per brief: `whsec_aiopen_r2_test` (set via env `WEBHOOK_SECRET`).

### M7 AI support
- `POST /api/support/ask` body `{question, order_id?}`.
- Agent tools: `get_order(order_id)`, `get_rider_location(order_id)`, `get_status_history(order_id)`.
- System prompt: answer only from tool output; never invent status; say "unknown" if data missing.
- Delay classifier: if no offer accepted -> "rider not assigned"; if rider offline > 60s -> "rider offline"; if restaurant not READY -> "restaurant delayed"; if in transit but slow -> "traffic/route". Returns classification + grounded answer.

## 8. Walkthrough answers (be ready to explain)

- **Prevent double assignment**: order row lock (`FOR UPDATE`) inside the dispatch transaction + atomic offer insert. Two workers cannot both hold the same order row; the second `SKIP LOCKED`s it.
- **Rider accepts after timeout**: offer `expires_at` passed; background ticker already flipped it to `expired`; accept's atomic `UPDATE ... WHERE status='pending' AND expires_at > now()` touches 0 rows -> reject with 409; order re-queued to next nearest rider.
- **Location writes scale**: Redis GEO `GEOADD` is O(log N); nearest-rider `GEORADIUS` is bounded by radius; Postgres `rider_locations` table is append-only, partitioned or archived later if needed. 5s pings x 100 riders = 20 writes/s, trivial.

## 9. How to read the code we will write (line-by-line meaning)

When we write each file, I will explain every line. In advance, here is the vocabulary:

- `Depends(get_db)` — FastAPI injects a DB session per request; closed after the response.
- `SELECT ... FOR UPDATE` — row lock; blocks other transactions on the same row until commit/rollback.
- `SKIP LOCKED` — if another worker locked the row, skip it and take the next one (dispatch queue).
- `hmac.compare_digest(a, b)` — constant-time comparison; prevents timing attacks on the webhook signature.
- `text/event-stream` — SSE content type; server pushes lines like `data: {...}\n\n`.
- `BackgroundTasks` / `asyncio.create_task` — work after response sent or alongside the request.
- `redis.georadius` / `GEORADIUS` — find members within a circle; used for nearest rider.
- `JWT encode/decode` — signed token; server trusts it only if signature verifies and not expired.

## 10. Build plan (phases)

1. Repo init, stack install, config + security + errors + validation.
2. DB session + models + migrations (SQLModel metadata).
3. Order API: create (idempotent), status transition (state machine), get.
4. Rider API: location, offers list, accept.
5. Dispatch worker + Redis GEO + offline detection + 30s expiry ticker.
6. Tracking SSE + ETA broadcast.
7. Payments webhook: HMAC verify + idempotent processing.
8. Eval actors hook + OpenAPI docs check.
9. AI support agent.
10. Tests: dispatch race (100 riders / 300 orders, zero double assignment), state machine, webhook forgery/replay.
11. Simulator script (200 orders, 100 moving riders).
12. Deploy + README + .env.example.

## 11. Decisions I need from you

1. Stack: FastAPI + SQLModel + Redis (recommended) or pure stdlib `http.server`?
2. Redis available locally or via Docker? If no, I fall back to in-memory + SQLite for dev.
3. Deploy target: local only, Docker, or cloud (Fly/Railway/AWS)?
4. JWT secret value (env `JWT_SECRET`) — I will not hardcode it.
5. Approve plan -> I start with Phase 1.

Reply with your choices; I will not write code until you say go.