"""Dispatch service: nearest-rider offers, atomic accept, 30s expiry, capacity guard."""
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.config import get_settings
from app.core.redis_client import get_redis
from app.models.offer import Offer
from app.models.order import Order
from app.models.rider import Rider
from app.services.tracking import publish_tracking, haversine_m


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _expires_at_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=get_settings().offer_ttl_seconds)).isoformat()


def enqueue_dispatch(order_id: str):
    """Push order id to Redis dispatch queue. Worker pops and assigns."""
    r = get_redis()
    r.rpush("dispatch:queue", order_id)


def release_rider_capacity(db: Session, rider_id: str):
    """Decrement a rider's load after an order completes; free them when load hits 0."""
    rider = db.get(Rider, rider_id)
    if not rider:
        return
    rider.current_load = max(0, rider.current_load - 1)
    rider.status = "online" if rider.current_load == 0 else "busy"
    rider.last_seen = _now_iso()
    db.add(rider)
    db.commit()


def _claim_capacity(db: Session, rider_id: str) -> Rider | None:
    """Atomically reserve one capacity slot on a rider. None if already full."""
    result = db.exec(
        select(Rider).where(Rider.id == rider_id, Rider.current_load < Rider.capacity).with_for_update()
    ).first()
    if not result:
        return None
    result.current_load += 1
    db.add(result)
    return result


def _create_offer(db: Session, order_id: str, rider_id: str, lat: float, lng: float) -> Offer | None:
    """Insert a pending offer for order->rider. None if another dispatch won the slot."""
    offer = Offer(
        id=str(uuid.uuid4()),
        order_id=order_id,
        rider_id=rider_id,
        status="pending",
        expires_at=_expires_at_iso(),
    )
    db.add(offer)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    db.refresh(offer)
    return offer


def _surge_active(db: Session) -> bool:
    """True when ready orders outnumber available riders beyond threshold."""
    ready = db.exec(select(Order).where(Order.status == "READY")).all()
    riders = db.exec(
        select(Rider).where(Rider.status == "online", Rider.current_load < Rider.capacity)
    ).all()
    if not riders:
        return bool(ready)
    return len(ready) / len(riders) > get_settings().surge_threshold


def _dispatch_radius(db: Session) -> int:
    """Search radius: wider during surge so no ready order starves."""
    base = 50000
    if _surge_active(db):
        return int(base * get_settings().surge_radius_multiplier)
    return base


def _candidates_from_db(db: Session, lat: float, lng: float, radius_m: int) -> list[str]:
    """Fetch online riders under capacity, compute haversine distance, sort nearest first."""
    riders = db.exec(select(Rider).where(Rider.status == "online", Rider.current_load < Rider.capacity)).all()
    scored = []
    for rider in riders:
        if rider.lat is None or rider.lng is None:
            continue
        dist = haversine_m(lat, lng, rider.lat, rider.lng)
        if dist <= radius_m:
            scored.append((rider.id, dist))
    scored.sort(key=lambda x: x[1])
    return [rider_id for rider_id, _ in scored]


def find_nearest_rider(r: Any, order_lat: float, order_lng: float, radius_m: int = 50000) -> list[str]:
    """Nearby rider ids sorted by distance. Redis GEO fast path."""
    try:
        members = r.georadius("riders:pos", order_lng, order_lat, radius_m, unit="m",
                              withdist=True, sort="ASC", count=20)
        if members:
            return [m[0].decode() if isinstance(m[0], bytes) else m[0] for m in members]
    except Exception:
        pass
    return []


def create_offers(db: Session, r: Any, order_id: str):
    """For a READY order: lock row, find nearest available rider, create pending offer."""
    # FOR UPDATE SKIP LOCKED is PostgreSQL. SQLite (dev) ignores skip_locked.
    stmt = select(Order).where(Order.id == order_id).with_for_update(skip_locked=True)
    order = db.exec(stmt).first()
    if not order or order.status != "READY":
        return

    # One pending offer per order, enforced inside the row lock so concurrent
    # dispatches can't both decide to offer. DB partial unique index is the backstop.
    existing = db.exec(
        select(Offer).where(Offer.order_id == order_id, Offer.status == "pending").with_for_update()
    ).first()
    if existing:
        return

    lat = order.restaurant_lat if order.restaurant_lat is not None else 0.0
    lng = order.restaurant_lng if order.restaurant_lng is not None else 0.0

    # Surge-aware: widen search radius when demand outstrips supply
    radius_m = _dispatch_radius(db)

    # Try Redis GEO first, then DB scan; combine so riders missing from GEO
    # (e.g. never geoadded) are still considered. Offline/full GEO members
    # are skipped in the loop below.
    geo_ids = find_nearest_rider(r, lat, lng, radius_m=radius_m) or []
    db_ids = _candidates_from_db(db, lat, lng, radius_m=radius_m)
    seen = set()
    candidate_ids = []
    for rid in geo_ids + db_ids:
        if rid not in seen:
            seen.add(rid)
            candidate_ids.append(rid)

    for rider_id in candidate_ids:
        rider = db.get(Rider, rider_id)
        if not rider or rider.status != "online":
            continue
        claimed = _claim_capacity(db, rider_id)
        if not claimed:
            continue
        offer = _create_offer(db, order_id, rider_id, lat, lng)
        if not offer:
            continue  # integrity error: another dispatch won this order's slot
        # Batch: offer a second nearby READY order to the same rider if capacity remains
        _try_batch(db, r, order_id, rider_id, lat, lng)
        return  # one offer per order (plus optional batch partner)


def _try_batch(db: Session, r: Any, order_id: str, rider_id: str, lat: float, lng: float):
    """Offer a second nearby READY, paid order to a rider with remaining capacity."""
    if not get_settings().batch_enabled:
        return
    rider = db.get(Rider, rider_id)
    if not rider or rider.current_load >= rider.capacity:
        return
    if rider.current_load >= get_settings().batch_max_orders:
        return
    candidates = db.exec(
        select(Order).where(Order.id != order_id, Order.status == "READY", Order.paid == True)
    ).all()
    for other in candidates:
        existing = db.exec(
            select(Offer).where(Offer.order_id == other.id, Offer.status == "pending")
        ).first()
        if existing:
            continue
        if other.restaurant_lat is None or other.restaurant_lng is None:
            continue
        dist = haversine_m(lat, lng, other.restaurant_lat, other.restaurant_lng)
        if dist > get_settings().batch_max_distance_m:
            continue
        claimed = _claim_capacity(db, rider_id)
        if not claimed:
            break  # rider full now
        offer = _create_offer(db, other.id, rider_id, other.restaurant_lat, other.restaurant_lng)
        if offer:
            publish_tracking(
                r,
                str(other.id),
                {"event": "rider_assigned", "rider_id": rider_id, "order_id": str(other.id), "status": "BATCHED"},
            )
        break


def accept_offer(db: Session, r: Any, rider_id: str, offer_id: str, user_sub: str):
    """Atomically claim a pending, unexpired offer. Rejects late accepts."""
    offer = db.exec(select(Offer).where(Offer.id == offer_id).with_for_update()).first()
    if not offer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="offer not found")
    if str(offer.rider_id) != rider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="offer not for this rider")
    if offer.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="offer already handled")
    if _now_iso() > offer.expires_at:
        offer.status = "expired"
        db.add(offer)
        db.commit()
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="offer expired")

    order = db.get(Order, offer.order_id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="order not found")
    # ACCEPTED requires payment succeeded (M6) — validate before mutating any state
    if not order.paid:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="order not paid; payment required before accept")
    # Offer was created on a READY order; reject accepts on cancelled/delivered orders
    if order.status not in ("PLACED", "READY"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="order not open for dispatch")

    offer.status = "accepted"
    db.add(offer)
    order.rider_id = rider_id
    # Dispatch only offers READY orders; accept assigns the rider without
    # regressing READY back to ACCEPTED (ACCEPTED is set by the restaurant
    # after payment, before READY).
    if order.status == "PLACED":
        order.status = "ACCEPTED"
    db.add(order)

    rider = db.get(Rider, rider_id)
    rider.status = "busy"
    db.add(rider)

    db.commit()

    # Broadcast to tracking channel
    publish_tracking(r, str(order.id), {
        "event": "rider_assigned",
        "rider_id": rider_id,
        "order_id": str(order.id),
        "status": "ACCEPTED",
    })
    return {"status": "accepted", "offer_id": offer_id, "order_id": str(order.id)}


def _release_rider_slot(db: Session, rider: Rider, now: str) -> None:
    """Free one capacity slot previously claimed by a dead offer."""
    rider.current_load = max(0, rider.current_load - 1)
    rider.status = "online" if rider.current_load == 0 else "busy"
    rider.last_seen = now
    db.add(rider)


def expire_offers(db: Session, r: Any):
    """Ticker: flip pending offers past expires_at to expired; order returns to READY.

    An expired offer held a rider capacity slot, so the slot is released here —
    otherwise riders slowly saturate and orders stop getting offers.
    """
    now = _now_iso()
    expired = db.exec(select(Offer).where(Offer.status == "pending", Offer.expires_at < now)).all()
    for offer in expired:
        offer.status = "expired"
        order = db.get(Order, offer.order_id)
        if order and order.status == "READY":
            enqueue_dispatch(order.id)
        db.add(offer)
        if order:
            db.add(order)
        rider = db.get(Rider, offer.rider_id)
        if rider:
            _release_rider_slot(db, rider, now)
    db.commit()
    for offer in expired:
        publish_tracking(r, str(offer.order_id), {"event": "offer_expired", "offer_id": offer.id, "order_id": str(offer.order_id)})
