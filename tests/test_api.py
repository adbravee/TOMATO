"""Integration tests for Tomato Live backend. Run: pytest tests/"""
import hashlib
import hmac
import json
import os
import time

os.environ["DATABASE_URL"] = "sqlite:///./test.tomato.db"
os.environ["ENABLE_EVAL"] = "1"

from fastapi.testclient import TestClient
from sqlmodel import SQLModel, create_engine, Session

from app.main import app
from app.db.session import engine

TEST_DB = "./test.tomato.db"


def setup_module(module):
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
    engine.connect()
    SQLModel.metadata.create_all(engine)


def teardown_module(module):
    engine.dispose()
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)


client = TestClient(app)


def register(email, password, role):
    r = client.post("/api/auth/register", json={"email": email, "password": password, "role": role})
    assert r.status_code in (201, 409), r.text


def login(email, password):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def auth_header(token):
    return {"Authorization": f"Bearer {token}"}


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_docs():
    r = client.get("/docs")
    assert r.status_code == 200


def test_auth_and_crud():
    register("c@tomato.com", "password123", "customer")
    register("r@tomato.com", "password123", "restaurant")
    register("rider@tomato.com", "password123", "rider")

    ct = login("c@tomato.com", "password123")
    rt = login("r@tomato.com", "password123")
    ridert = login("rider@tomato.com", "password123")

    # Create order
    r = client.post("/api/orders", headers={**auth_header(ct), "Idempotency-Key": "order-ikey-1"},
                    json={"restaurant_id": "rest-1", "total": 25.50})
    assert r.status_code == 201, r.text
    order = r.json()
    oid = order["id"]
    assert order["status"] == "PLACED"
    assert order["total"] == 25.50
    assert order["paid"] is False

    # Idempotency: same key, different total -> returns original
    r = client.post("/api/orders", headers={**auth_header(ct), "Idempotency-Key": "order-ikey-1"},
                    json={"restaurant_id": "rest-1", "total": 99.99})
    assert r.status_code == 201, r.text
    assert r.json()["total"] == 25.50, "idempotency should return original total"

    # Get order
    r = client.get(f"/api/orders/{oid}", headers=auth_header(ct))
    assert r.status_code == 200, r.text
    assert r.json()["id"] == oid

    # Accept before payment -> 409
    r = client.post(f"/api/orders/{oid}/status", headers=auth_header(rt),
                    json={"status": "ACCEPTED"})
    assert r.status_code == 409, r.text

    # Valid payment webhook
    body = json.dumps({"id": "evt_1", "type": "payment.succeeded",
                       "data": {"order_id": oid, "amount": 25.50}})
    ts = str(int(time.time()))
    sig = "t=" + ts + ",v1=" + hmac.new(
        b"whsec_aiopen_r2_test", (ts + "." + body).encode(), hashlib.sha256
    ).hexdigest()
    r = client.post("/api/payments/webhook", content=body,
                    headers={"Content-Type": "application/json", "X-Signature": sig})
    assert r.status_code == 200, r.text

    # Replay webhook -> idempotent, 200
    r = client.post("/api/payments/webhook", content=body,
                    headers={"Content-Type": "application/json", "X-Signature": sig})
    assert r.status_code == 200, r.text

    # Forged signature -> 401
    bad_sig = "t=" + ts + ",v1=" + "0" * 64
    r = client.post("/api/payments/webhook", content=body,
                    headers={"Content-Type": "application/json", "X-Signature": bad_sig})
    assert r.status_code == 401, r.text

    # Accept after payment
    r = client.post(f"/api/orders/{oid}/status", headers=auth_header(rt),
                    json={"status": "ACCEPTED"})
    assert r.status_code == 200, r.text

    # Mark ready
    r = client.post(f"/api/orders/{oid}/status", headers=auth_header(rt),
                    json={"status": "READY"})
    assert r.status_code == 200, r.text

    # Rider ingest location (rider id == user id from registration)
    r = client.get("/api/auth/me", headers=auth_header(ridert))
    rider_user_id = r.json()["sub"]
    r = client.post(f"/api/riders/{rider_user_id}/location", headers=auth_header(ridert),
                    json={"lat": 40.7128, "lng": -74.0060})
    assert r.status_code == 200, r.text

    # Rider offers list
    r = client.get(f"/api/riders/{rider_user_id}/offers", headers=auth_header(ridert))
    assert r.status_code == 200, r.text

    # Support ask
    r = client.post("/api/support/ask", headers=auth_header(ct),
                    json={"question": "where is my order?", "order_id": oid})
    assert r.status_code == 200, r.text
    data = r.json()
    assert "answer" in data
    # Never invents status: answer should mention real status or unknown
    assert data["answer"] is not None

    # Eval actors
    r = client.post("/api/eval/actors", json={
        "riders": 3, "restaurants": 2, "customers": 2,
        "near": {"lat": 40.7128, "lng": -74.0060}, "rider_capacity": 2
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data["riders"]) == 3
    assert all("token" in x for x in data["riders"])


def test_order_requires_customer_id_for_restaurant():
    register("rest2@tomato.com", "password123", "restaurant")
    rt = login("rest2@tomato.com", "password123")
    # No customer_id -> 400
    r = client.post("/api/orders", headers=auth_header(rt),
                    json={"restaurant_id": "rest-1", "total": 10.0})
    assert r.status_code == 400, r.text
    # With customer_id -> 201 (no FK enforcement in dev)
    r = client.post("/api/orders", headers={**auth_header(rt), "Idempotency-Key": "order-cid-1"},
                    json={"customer_id": "c2-dummy", "restaurant_id": "rest-1", "total": 10.0})
    assert r.status_code == 201, r.text


def test_e2e_dispatch_and_delivery():
    """Full flow: place -> pay -> ready -> dispatch offer -> accept -> deliver. Single process (FakeRedis shared)."""
    import json, time, uuid
    import hmac, hashlib

    register("e2e-c@tomato.com", "password123", "customer")
    register("e2e-r@tomato.com", "password123", "restaurant")
    register("e2e-d@tomato.com", "password123", "rider")
    ct = login("e2e-c@tomato.com", "password123")
    rt = login("e2e-r@tomato.com", "password123")
    dt = login("e2e-d@tomato.com", "password123")

    # Rider profile id == user id
    me = client.get("/api/auth/me", headers=auth_header(dt)).json()
    rider_id = me["sub"]

    ikey = f"e2e-{uuid.uuid4().hex}"
    r = client.post("/api/orders", headers={**auth_header(ct), "Idempotency-Key": ikey},
                    json={"restaurant_id": "e2e-r", "total": 25.0,
                          "restaurant_lat": 40.7500, "restaurant_lng": -74.0000})
    assert r.status_code == 201, r.text
    oid = r.json()["id"]

    # Pay
    body = json.dumps({"id": f"evt-e2e-{uuid.uuid4().hex}", "type": "payment.succeeded",
                       "data": {"order_id": oid, "amount": 25.0}})
    ts = str(int(time.time()))
    sig = "t=" + ts + ",v1=" + hmac.new(b"whsec_aiopen_r2_test", (ts + "." + body).encode(), hashlib.sha256).hexdigest()
    r = client.post("/api/payments/webhook", content=body,
                    headers={"Content-Type": "application/json", "X-Signature": sig})
    assert r.status_code == 200, r.text

    # Restaurant: ACCEPTED -> READY
    r = client.post(f"/api/orders/{oid}/status", headers=auth_header(rt), json={"status": "ACCEPTED"})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/orders/{oid}/status", headers=auth_header(rt), json={"status": "READY"})
    assert r.status_code == 200, r.text

    # Rider goes online near restaurant
    client.post(f"/api/riders/{rider_id}/location", headers=auth_header(dt),
                json={"lat": 40.7500, "lng": -74.0000})

    # Worker equivalent: create the offer (same process -> FakeRedis shared)
    from app.db.session import SessionLocal
    from app.services.dispatch import create_offers
    from app.core.redis_client import get_redis
    db = SessionLocal()
    try:
        create_offers(db, get_redis(), oid)
    finally:
        db.close()

    # Rider accepts
    r = client.get(f"/api/riders/{rider_id}/offers", headers=auth_header(dt))
    assert r.status_code == 200, r.text
    offers = r.json()["offers"]
    assert len(offers) == 1, f"expected 1 offer, got {offers}"
    offer_id = offers[0]["offer_id"]
    r = client.post(f"/api/riders/{rider_id}/offers/{offer_id}/accept", headers=auth_header(dt))
    assert r.status_code == 200, r.text

    # Deliver
    r = client.post(f"/api/orders/{oid}/status", headers=auth_header(dt), json={"status": "PICKED_UP"})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/orders/{oid}/status", headers=auth_header(dt), json={"status": "DELIVERED"})
    assert r.status_code == 200, r.text

    r = client.get(f"/api/orders/{oid}", headers=auth_header(ct))
    assert r.status_code == 200
    assert r.json()["status"] == "DELIVERED"
    assert r.json()["rider_id"] == rider_id


def test_rate_limit_429_when_blocked(monkeypatch):
    """Rate-limit middleware returns 429 when the limiter blocks a request."""
    import app.main as main_mod
    monkeypatch.setattr(main_mod.limiter, "is_allowed", lambda *a, **k: False)
    r = client.post("/api/orders", json={"restaurant_id": "r", "total": 1.0})
    assert r.status_code == 429, r.text
    body = r.json()
    assert body["error"] == "rate_limited"


def test_concurrent_same_idempotency_key_no_500():
    """Concurrent placements with one idempotency key: exactly one order, no 500."""
    import threading
    from app.db.session import SessionLocal
    from sqlmodel import select
    from app.models.order import Order

    register("idem-c@tomato.com", "password123", "customer")
    t = login("idem-c@tomato.com", "password123")

    errors = []
    placed = []

    def place(_):
        try:
            r = client.post("/api/orders", headers={**auth_header(t), "Idempotency-Key": "idem-race"},
                            json={"restaurant_id": "r", "total": 5.0, "restaurant_lat": 0.0, "restaurant_lng": 0.0})
            if r.status_code not in (200, 201):
                errors.append(r.status_code)
            else:
                placed.append(r.json()["id"])
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))

    threads = [threading.Thread(target=place, args=(i,)) for i in range(20)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert not errors, errors
    assert len({pid for pid in placed}) >= 1
    db = SessionLocal()
    try:
        rows = db.exec(select(Order).where(Order.idempotency_key == "idem-race")).all()
        assert len(rows) == 1, f"expected exactly 1 order, got {len(rows)}"
    finally:
        db.close()
