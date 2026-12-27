"""Rider API: location ingest, offers list, atomic offer accept."""
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlmodel import Session, select

from app.api.deps import DbSession, CurrentUser, RequireRider
from app.core.config import get_settings
from app.core.redis_client import get_redis
from app.models.location import RiderLocation
from app.models.offer import Offer
from app.models.order import Order
from app.models.rider import Rider
from app.schemas.rider import LocationIn, OfferOut
from app.services.dispatch import accept_offer
from app.services.tracking import manager, haversine_m

router = APIRouter()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@router.post("/riders/{rider_id}/location")
def ingest_location(
    db: DbSession,
    user: CurrentUser,
    rider_id: str = Path(...),
    payload: LocationIn = None,
):
    if payload is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="location required")
    r = get_redis()

    rider = db.get(Rider, rider_id)
    if not rider:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="rider not found")
    if str(rider.user_id) != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your rider profile")

    # Postgres: append location history
    db.add(RiderLocation(rider_id=rider_id, lat=payload.lat, lng=payload.lng))
    # Redis GEO: fast nearest-rider queries; TTL 60s -> silent riders drop offline
    r.geoadd("riders:pos", (payload.lng, payload.lat, rider_id))
    r.expire(f"rider:{rider_id}:seen", get_settings().rider_offline_seconds)

    rider.lat = payload.lat
    rider.lng = payload.lng
    rider.last_seen = _now_iso()
    rider.status = "online"
    db.add(rider)
    db.commit()

    # Broadcast live location + ETA to this rider's active orders (live tracking)
    active = db.exec(select(Order).where(Order.rider_id == rider_id,
                                         Order.status.in_(["ACCEPTED", "READY", "PICKED_UP"]))).all()
    for order in active:
        eta = None
        if order.restaurant_lat is not None and order.restaurant_lng is not None:
            dist = haversine_m(payload.lat, payload.lng, order.restaurant_lat, order.restaurant_lng)
            eta = int(dist / 4.17)
        manager.broadcast(str(order.id), {
            "event": "rider_location",
            "rider_id": rider_id,
            "order_id": str(order.id),
            "lat": payload.lat,
            "lng": payload.lng,
            "ts": _now_iso(),
            "eta_seconds": eta,
        })

    return {"status": "ok"}


@router.get("/riders/{rider_id}/offers", response_model=list[OfferOut])
def list_offers(rider_id: str, db: DbSession, user: CurrentUser):
    rider = db.get(Rider, rider_id)
    if not rider:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="rider not found")
    if str(rider.user_id) != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your rider profile")

    offers = db.exec(select(Offer).where(Offer.rider_id == rider_id, Offer.status == "pending")).all()
    return [OfferOut(offer_id=o.id, order_id=o.order_id) for o in offers]


@router.post("/riders/{rider_id}/offers/{offer_id}/accept")
def accept_offer_endpoint(
    db: DbSession,
    user: CurrentUser,
    rider_id: str,
    offer_id: str = Path(...),
):
    return accept_offer(db, r=get_redis(), rider_id=rider_id, offer_id=offer_id, user_sub=user["sub"])
