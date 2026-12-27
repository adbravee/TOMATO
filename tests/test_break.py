"""Adversarial tests: expiry/cancel capacity leaks, double accept, late accept,
cross-rider accept, webhook forgery/replay, illegal transitions, idempotency.

Private DB + engine so this module can't clobber (or be clobbered by) the other
test modules. FakeRedis is process-wide; flushed in setup.
"""
import hashlib
import hmac
import os
import time
import uuid

from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session, select

from app.api.v1.endpoints.orders import OrderStatusUpdate, create_order, transition_order_status
from app.api.v1.endpoints.payments import _verify_signature
from app.core.config import get_settings
from app.core.redis_client import get_redis
from app.models.order import Order
from app.models.offer import Offer
from app.models.rider import Rider
from app.models.user import User
from app.schemas.order import OrderCreate
from app.services.dispatch import accept_offer, create_offers, expire_offers

TEST_DB_URL = "sqlite:///./test_break.tomato.db"
TEST_DB = "./test_break.tomato.db"

test_engine = create_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=test_engine, class_=Session)


_old_db_url = None


def setup_module(module):
    global _old_db_url
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
    _old_db_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_DB_URL
    get_settings.cache_clear()
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DB_URL)
    command.upgrade(cfg, "head")
    db = SessionLocal()
    try:
        db.add(User(id="u-cust", email="c@t.com", password_hash="x", role="customer"))
        db.add(User(id="u-rest", email="r@t.com", password_hash="x", role="restaurant"))
        db.add(Rider(id="rider-a", user_id="ua", capacity=1, status="online",
                     lat=40.7128, lng=-74.0060))
        db.add(Rider(id="rider-b", user_id="ub", capacity=1, status="online",
                     lat=40.7128, lng=-74.0060))
        db.commit()
    finally:
        db.close()
    get_redis().flushdb()


def teardown_module(module):
    test_engine.dispose()
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
    if _old_db_url is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = _old_db_url
    get_settings.cache_clear()


def _seed(db):
    # Reset rider capacity so tests are independent of leftover state from
    # earlier tests in this module (module-scoped DB).
    for rider in db.exec(select(Rider)).all():
        rider.current_load = 0
        rider.status = "online"
    db.commit()
    oid = f"order-{uuid.uuid4().hex[:6]}"
    db.add(Order(id=oid, customer_id="u-cust", restaurant_id="u-rest", status="READY",
                 total=10.0, restaurant_lat=40.7128, restaurant_lng=-74.0060, paid=True))
    db.commit()
    return oid


def _pending(db, order_id):
    return db.exec(select(Offer).where(Offer.order_id == order_id,
                                       Offer.status == "pending")).all()


def test_expiry_releases_rider_capacity():
    db = SessionLocal()
    try:
        oid = _seed(db)
        r = get_redis()
        create_offers(db, r, oid)
        offer = _pending(db, oid)[0]
        rider = db.get(Rider, offer.rider_id)
        assert rider.current_load == 1, "offer claimed a slot"

        offer.expires_at = "1970-01-01T00:00:00+00:00"
        db.add(offer)
        db.commit()
        expire_offers(db, r)
        db.expire_all()

        assert db.get(Offer, offer.id).status == "expired"
        rider = db.get(Rider, rider.id)
        assert rider.current_load == 0, "expiry must release the slot"
        assert rider.status == "online"

        # The rider can take a fresh order now
        oid2 = f"order-{uuid.uuid4().hex[:6]}"
        db.add(Order(id=oid2, customer_id="u-cust", restaurant_id="u-rest", status="READY",
                     total=10.0, restaurant_lat=40.7128, restaurant_lng=-74.0060, paid=True))
        db.commit()
        create_offers(db, r, oid2)
        assert len(_pending(db, oid2)) == 1, "order must get a new offer after expiry"
    finally:
        db.close()


def test_cancel_rejects_pending_offer_and_releases_capacity():
    db = SessionLocal()
    try:
        oid = _seed(db)
        r = get_redis()
        create_offers(db, r, oid)
        offer = _pending(db, oid)[0]
        rider_id = offer.rider_id
        assert db.get(Rider, rider_id).current_load == 1

        rest = {"sub": "u-rest", "role": "restaurant"}
        res = transition_order_status(oid, OrderStatusUpdate(status="CANCELLED"), db, rest)
        assert res.status == "CANCELLED"
        assert len(_pending(db, oid)) == 0, "cancel must reject the live offer"
        assert db.get(Rider, rider_id).current_load == 0, "cancel must release the slot"

        # Same rider can take another order
        oid2 = f"order-{uuid.uuid4().hex[:6]}"
        db.add(Order(id=oid2, customer_id="u-cust", restaurant_id="u-rest", status="READY",
                     total=10.0, restaurant_lat=40.7128, restaurant_lng=-74.0060, paid=True))
        db.commit()
        create_offers(db, r, oid2)
        assert len(_pending(db, oid2)) == 1
    finally:
        db.close()


def test_double_accept_and_cross_rider_are_rejected():
    db = SessionLocal()
    try:
        oid = _seed(db)
        r = get_redis()
        create_offers(db, r, oid)
        offer = _pending(db, oid)[0]

        res = accept_offer(db, r, "rider-a", offer.id, "ua")
        assert res["status"] == "accepted"

        try:
            accept_offer(db, r, "rider-a", offer.id, "ua")
            assert False, "second accept must fail"
        except HTTPException as e:
            assert e.status_code == 409, e.status_code

        try:
            accept_offer(db, r, "rider-b", offer.id, "ub")
            assert False, "cross-rider accept must fail"
        except HTTPException as e:
            assert e.status_code == 403, e.status_code
    finally:
        db.close()


def test_late_accept_is_410():
    db = SessionLocal()
    try:
        oid = _seed(db)
        r = get_redis()
        create_offers(db, r, oid)
        offer = _pending(db, oid)[0]
        offer.expires_at = "1970-01-01T00:00:00+00:00"
        db.add(offer)
        db.commit()
        try:
            accept_offer(db, r, "rider-a", offer.id, "ua")
            assert False, "late accept must fail"
        except HTTPException as e:
            assert e.status_code == 410, e.status_code
        db.expire_all()
        assert db.get(Offer, offer.id).status == "expired"
    finally:
        db.close()


def test_accept_rejects_cancelled_order():
    db = SessionLocal()
    try:
        oid = _seed(db)
        r = get_redis()
        create_offers(db, r, oid)
        offer = _pending(db, oid)[0]

        rest = {"sub": "u-rest", "role": "restaurant"}
        transition_order_status(oid, OrderStatusUpdate(status="CANCELLED"), db, rest)

        try:
            accept_offer(db, r, "rider-a", offer.id, "ua")
            assert False, "accept on cancelled order must fail"
        except HTTPException as e:
            assert e.status_code == 409, e.status_code
    finally:
        db.close()


def test_illegal_transitions():
    db = SessionLocal()
    try:
        oid = f"order-{uuid.uuid4().hex[:6]}"
        db.add(Order(id=oid, customer_id="u-cust", restaurant_id="u-rest", status="PLACED",
                     total=10.0, paid=False))
        db.commit()
        rest = {"sub": "u-rest", "role": "restaurant"}

        # PLACED -> READY illegal
        try:
            transition_order_status(oid, OrderStatusUpdate(status="READY"), db, rest)
            assert False
        except HTTPException as e:
            assert e.status_code == 409

        # ACCEPTED without payment
        try:
            transition_order_status(oid, OrderStatusUpdate(status="ACCEPTED"), db, rest)
            assert False
        except HTTPException as e:
            assert e.status_code == 409 and "paid" in str(e.detail).lower()

        # pay, then accept works
        order = db.get(Order, oid)
        order.paid = True
        db.add(order)
        db.commit()
        res = transition_order_status(oid, OrderStatusUpdate(status="ACCEPTED"), db, rest)
        assert res.status == "ACCEPTED"
    finally:
        db.close()


def test_webhook_signature_forgery_and_replay():
    body = b'{"id":"evt_x","type":"payment.succeeded","data":{"order_id":"o1","amount":10}}'

    def sign(ts: str) -> str:
        return "t=" + ts + ",v1=" + hmac.new(
            b"whsec_aiopen_r2_test", f"{ts}.".encode() + body, hashlib.sha256
        ).hexdigest()

    old_ts = str(1_700_000_000)  # far in the past -> replay window reject
    assert _verify_signature(body, sign(old_ts), "whsec_aiopen_r2_test") is False  # replay
    assert _verify_signature(body, "t=" + str(time.time()) + ",v1=" + "0" * 64,
                             "whsec_aiopen_r2_test") is False  # forgery
    assert _verify_signature(body, None, "whsec_aiopen_r2_test") is False  # missing header
    assert _verify_signature(body, sign(old_ts), "wrong-secret") is False  # wrong secret

    now_ts = str(int(time.time()))
    assert _verify_signature(body, sign(now_ts), "whsec_aiopen_r2_test") is True


def test_idempotency_replay_returns_same_order():
    db = SessionLocal()
    try:
        user = {"sub": "u-cust", "role": "customer"}
        payload = OrderCreate(restaurant_id="u-rest", total=12.5,
                              restaurant_lat=40.7128, restaurant_lng=-74.0060)
        first = create_order(payload, db, user, idempotency_key="ikey-break")
        second = create_order(payload, db, user, idempotency_key="ikey-break")
        assert first.id == second["id"]
        assert first.total == second["total"]
        rows = db.exec(select(Order).where(Order.idempotency_key == "ikey-break")).all()
        assert len(rows) == 1
    finally:
        db.close()
