"""Dispatch concurrency tests: zero double assignment, capacity respected."""
import os
import threading
import uuid

os.environ["DATABASE_URL"] = "sqlite:///./test_dispatch.tomato.db"
os.environ["ENABLE_EVAL"] = "1"

from alembic.config import Config
from alembic import command
from alembic.config import Config
from alembic import command
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.redis_client import FakeRedis, get_redis
from app.core.rate_limit import RateLimiter
from app.models.order import Order
from app.models.offer import Offer
from app.models.rider import Rider
from app.services.dispatch import create_offers, expire_offers, release_rider_capacity, accept_offer

TEST_DB_URL = "sqlite:///./test_dispatch.tomato.db"
TEST_DB = "./test_dispatch.tomato.db"

# Private engine so this module can't clobber (or be clobbered by) other test
# modules that import the shared app.db.session engine singleton.
test_engine = create_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=test_engine, class_=Session)


def setup_module(module):
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
    get_settings.cache_clear()
    # Migrations are the source of truth: upgrade head creates all tables plus
    # the partial unique index on offers(order_id) WHERE status='pending',
    # which is the backstop that makes the IntegrityError catch in
    # dispatch.create_offers work on SQLite (FOR UPDATE is a no-op there).
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DB_URL)
    command.upgrade(cfg, "head")
    # FakeRedis is a process-wide singleton shared with other test modules;
    # flush it so stale rider geo positions (e.g. from test_api) can't shadow
    # the DB fallback in find_nearest_rider.
    get_redis().flushdb()


def teardown_module(module):
    test_engine.dispose()
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)


def _seed(db, suffix):
    db.add(Rider(id=f"rider-a{suffix}", user_id=f"ua{suffix}", capacity=1, status="online", lat=40.7128, lng=-74.0060))
    db.add(Rider(id=f"rider-b{suffix}", user_id=f"ub{suffix}", capacity=1, status="online", lat=40.7128, lng=-74.0060))
    oid = f"order-{suffix}"
    db.add(Order(id=oid, customer_id="c1", restaurant_id="rest-1", status="READY",
                 total=10.0, restaurant_lat=40.7128, restaurant_lng=-74.0060, paid=True))
    db.commit()
    return oid


def _pending_offers(db, order_id):
    q = select(Offer).where(Offer.order_id == order_id, Offer.status == "pending")
    return db.exec(q).all()


def test_single_dispatch_one_offer():
    db = SessionLocal()
    try:
        oid = _seed(db, "-single")
        r = get_redis()
        r.delete("dispatch:queue")
        create_offers(db, r, oid)
        offers = _pending_offers(db, oid)
        assert len(offers) == 1, f"expected 1 offer, got {len(offers)}"
        assert offers[0].status == "pending"
        rider = db.get(Rider, offers[0].rider_id)
        assert rider.current_load == 1
    finally:
        db.close()


def test_concurrent_dispatch_no_double_assignment():
    db = SessionLocal()
    try:
        oid = _seed(db, "-concurrent")
        r = get_redis()
        r.delete("dispatch:queue")

        errors = []
        lock = threading.Lock()

        def worker():
            try:
                db2 = SessionLocal()
                try:
                    create_offers(db2, r, oid)
                finally:
                    db2.close()
            except Exception as e:
                with lock:
                    errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        offers = _pending_offers(db, oid)
        assert len(offers) == 1, f"double assignment: {len(offers)} offers for one order"
        assert len(errors) == 0, f"errors: {errors}"
    finally:
        db.close()


def test_capacity_respected():
    db = SessionLocal()
    try:
        oid1 = _seed(db, "-cap-1")
        oid2 = _seed(db, "-cap-2")
        r = get_redis()
        r.delete("dispatch:queue")
        create_offers(db, r, oid1)
        create_offers(db, r, oid2)
        offers = db.exec(select(Offer).where(Offer.status == "pending")).all()
        rider_a_offers = [o for o in offers if o.rider_id == "rider-a-cap-1"]
        assert len(rider_a_offers) <= 1, "capacity exceeded for rider-a"
    finally:
        db.close()


def test_expired_offer_returns_order_to_ready_and_reenqueues():
    db = SessionLocal()
    try:
        oid = _seed(db, "-expire")
        r = get_redis()
        r.delete("dispatch:queue")
        create_offers(db, r, oid)
        offer = db.exec(select(Offer).where(Offer.order_id == oid, Offer.status == "pending")).first()
        assert offer is not None
        # Force expiry
        offer.expires_at = "1970-01-01T00:00:00+00:00"
        db.add(offer)
        db.commit()
        expire_offers(db, r)
        db.expire_all()
        offer = db.get(Offer, offer.id)
        assert offer.status == "expired"
        order = db.get(Order, oid)
        assert order.status == "READY"
        # Re-enqueued so the worker will dispatch again
        item = r.blpop("dispatch:queue", timeout=2)
        assert item is not None
        _, queued_id = item
        assert (queued_id.decode() if isinstance(queued_id, bytes) else queued_id) == oid
    finally:
        db.close()


def test_capacity_released_after_delivery():
    db = SessionLocal()
    try:
        oid = _seed(db, "-release")
        r = get_redis()
        r.delete("dispatch:queue")
        create_offers(db, r, oid)
        offer = db.exec(select(Offer).where(Offer.order_id == oid, Offer.status == "pending")).first()
        rider = db.get(Rider, offer.rider_id)
        assert rider.current_load == 1
        release_rider_capacity(db, rider.id)
        db.expire_all()
        rider = db.get(Rider, rider.id)
        assert rider.current_load == 0
        assert rider.status == "online"
    finally:
        db.close()


def test_accept_rejects_unpaid_order():
    db = SessionLocal()
    try:
        oid = _seed(db, "-unpaid")  # order created paid=True; flip to unpaid below
        order = db.get(Order, oid)
        order.paid = False
        db.add(order)
        db.commit()
        r = get_redis()
        r.delete("dispatch:queue")
        create_offers(db, r, oid)
        offer = db.exec(select(Offer).where(Offer.order_id == oid, Offer.status == "pending")).first()
        rider = db.get(Rider, offer.rider_id)
        # Not paid -> 409
        try:
            accept_offer(db, r, rider.id, offer.id, rider.id)
            assert False, "expected 409 for unpaid order"
        except HTTPException as e:
            assert e.status_code == 409, e.status_code
        # Pay it -> accept succeeds
        order = db.get(Order, oid)
        order.paid = True
        db.add(order)
        db.commit()
        # Offer may have been left pending; re-fetch
        offer = db.exec(select(Offer).where(Offer.order_id == oid, Offer.status == "pending")).first()
        assert offer is not None
        res = accept_offer(db, r, rider.id, offer.id, rider.id)
        assert res["status"] == "accepted"
    finally:
        db.close()


def test_georadius_returns_nearest_first():
    r = get_redis()
    r.delete("riders:pos")
    r.geoadd("riders:pos", (-74.0, 40.7, "far"), (-74.001, 40.701, "near"), (-74.05, 40.75, "mid"))
    members = r.georadius("riders:pos", -74.001, 40.701, 50000, unit="m", withdist=True, sort="ASC", count=10)
    ids = [m[0] for m in members]
    assert ids[0] == "near", f"expected nearest first, got {ids}"
    dist_by_id = {m[0]: m[1] for m in members}
    assert ids == sorted(ids, key=lambda i: dist_by_id[i]), "not sorted by distance"


def test_rate_limiter_blocks_after_limit():
    r = FakeRedis()
    lim = RateLimiter(r)
    assert lim.is_allowed("k", 2) is True
    assert lim.is_allowed("k", 2) is True
    assert lim.is_allowed("k", 2) is False
    # Different key is independent
    assert lim.is_allowed("other", 2) is True


def test_surge_widens_radius_dispatches_far_order():
    db = SessionLocal()
    try:
        # Neutralize pre-existing riders so rider-surge is the only available rider
        for existing in db.exec(select(Rider)).all():
            existing.current_load = existing.capacity
            db.add(existing)
        rider = Rider(id="rider-surge", user_id="u-surge", capacity=1, status="online",
                      lat=40.7128, lng=-74.0060)
        db.add(rider)
        # Far order ~54km away: beyond 50km normal radius, inside 100km surge radius
        oid_far = f"order-surge-far-{uuid.uuid4().hex[:6]}"
        db.add(Order(id=oid_far, customer_id="c1", restaurant_id="rest-1", status="READY",
                     total=10.0, restaurant_lat=41.2, restaurant_lng=-74.0060, paid=True))
        # Two more ready orders near rider to trigger surge (3 ready / 1 available rider = 3 > 2.0)
        for i in range(2):
            oid = f"order-surge-near-{i}-{uuid.uuid4().hex[:6]}"
            db.add(Order(id=oid, customer_id="c1", restaurant_id="rest-1", status="READY",
                         total=10.0, restaurant_lat=40.7128, restaurant_lng=-74.0060, paid=True))
        db.commit()
        r = get_redis()
        r.delete("dispatch:queue")
        create_offers(db, r, oid_far)
        offer = db.exec(select(Offer).where(Offer.order_id == oid_far, Offer.status == "pending")).first()
        assert offer is not None, "far order should be dispatched during surge"
        assert offer.rider_id == "rider-surge"
    finally:
        db.close()


def test_batch_combines_two_nearby_orders_on_one_rider():
    db = SessionLocal()
    try:
        # Neutralize pre-existing riders so rider-batch is the only available rider
        for existing in db.exec(select(Rider)).all():
            existing.current_load = existing.capacity
            db.add(existing)
        rider = Rider(id="rider-batch", user_id="u-batch", capacity=2, status="online", lat=40.7128, lng=-74.0060)
        db.add(rider)
        oid1 = f"order-batch-1-{uuid.uuid4().hex[:6]}"
        oid2 = f"order-batch-2-{uuid.uuid4().hex[:6]}"
        db.add(Order(id=oid1, customer_id="c1", restaurant_id="rest-1", status="READY",
                     total=10.0, restaurant_lat=40.7128, restaurant_lng=-74.0060, paid=True))
        db.add(Order(id=oid2, customer_id="c1", restaurant_id="rest-1", status="READY",
                     total=10.0, restaurant_lat=40.7135, restaurant_lng=-74.0065, paid=True))
        db.commit()
        r = get_redis()
        r.delete("dispatch:queue")
        create_offers(db, r, oid1)
        offers = db.exec(select(Offer).where(Offer.status == "pending")).all()
        batch_offers = [o for o in offers if o.rider_id == "rider-batch"]
        assert len(batch_offers) == 2, f"expected 2 batched offers on rider-batch, got {len(batch_offers)}: {[o.order_id for o in batch_offers]}"
        assert any(o.order_id == oid1 for o in batch_offers), "oid1 not batched"
        db.expire_all()
        rider = db.get(Rider, "rider-batch")
        assert rider.current_load == 2
    finally:
        db.close()
