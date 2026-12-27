"""Order API: create (idempotent), status transition (state machine), get."""
import uuid
import asyncio
import json
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.api.deps import DbSession, CurrentUser
from app.core.config import get_settings
from app.core.idempotency import IdempotencyStore
from app.core.validation import require_nonempty
from app.core.redis_client import get_redis
from app.models.offer import Offer
from app.models.order import Order
from app.models.rider import Rider
from app.models.status_history import OrderStatusHistory
from app.schemas.order import OrderCreate, OrderStatusUpdate, OrderOut
from app.services.dispatch import enqueue_dispatch, release_rider_capacity
from app.services.tracking import manager

router = APIRouter()

ALLOWED_TRANSITIONS = {
    "PLACED": ["ACCEPTED", "CANCELLED"],
    "ACCEPTED": ["READY", "CANCELLED"],
    "READY": ["PICKED_UP", "CANCELLED"],
    "PICKED_UP": ["DELIVERED"],
}


def _legal_transition(current: str, next_status: str) -> bool:
    return next_status in ALLOWED_TRANSITIONS.get(current, [])


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@router.post("/orders", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
def create_order(
    payload: OrderCreate,
    db: DbSession,
    user: CurrentUser,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    store = IdempotencyStore(get_redis())

    # Idempotency: retry with same key returns stored response instead of duplicating
    if idempotency_key:
        cached = store.get(idempotency_key)
        if cached:
            return cached

    # Customer creates for themselves; restaurant/admin may specify customer_id
    if user["role"] == "customer":
        customer_id = user["sub"]
    else:
        customer_id = require_nonempty(payload.customer_id, "customer_id")

    order = Order(
        id=str(uuid.uuid4()),
        customer_id=customer_id,
        restaurant_id=payload.restaurant_id,
        status="PLACED",
        total=payload.total,
        restaurant_lat=payload.restaurant_lat,
        restaurant_lng=payload.restaurant_lng,
        idempotency_key=idempotency_key,
        paid=False,
    )
    db.add(order)
    history = OrderStatusHistory(order_id=order.id, status="PLACED")
    db.add(history)
    try:
        db.flush()
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "idempotency_key" not in str(exc):
            raise
        # A concurrent request with the same idempotency key won the insert race.
        # Return that order instead of 500 — idempotent retry semantics.
        existing = db.exec(select(Order).where(Order.idempotency_key == idempotency_key)).first()
        if existing is None:
            raise
        return OrderOut.model_validate(existing)
    db.refresh(order)

    result = OrderOut.model_validate(order)
    if idempotency_key:
        store.set(idempotency_key, result.model_dump(mode="json"))
    return result


@router.post("/orders/{order_id}/status", response_model=OrderOut)
def transition_order_status(
    order_id: str,
    payload: OrderStatusUpdate,
    db: DbSession,
    user: CurrentUser,
):
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="order not found")

    next_status = payload.status.upper()
    if not _legal_transition(order.status, next_status):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"illegal transition {order.status} -> {next_status}",
        )

    # ACCEPTED requires payment succeeded (M6)
    if next_status == "ACCEPTED" and not order.paid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="order not paid; payment required before accept",
        )

    # Role enforcement
    if user["role"] == "restaurant" and next_status in ("PICKED_UP", "DELIVERED"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="restaurant cannot set this status")
    if user["role"] == "rider" and next_status in ("ACCEPTED", "READY"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="rider cannot set this status")
    if user["role"] == "rider" and str(order.rider_id) != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your order")

    order.status = next_status
    order.updated_at = _now_iso()
    if next_status == "DELIVERED":
        order.delivered_at = order.updated_at

    db.add(OrderStatusHistory(order_id=order.id, status=next_status))

    # Cancel kills any live offers and frees their rider capacity slots,
    # otherwise a cancelled READY order leaves riders permanently occupied.
    if next_status == "CANCELLED":
        for offer in db.exec(
            select(Offer).where(Offer.order_id == order_id, Offer.status == "pending")
        ).all():
            offer.status = "rejected"
            rider = db.get(Rider, offer.rider_id)
            if rider:
                rider.current_load = max(0, rider.current_load - 1)
                rider.status = "online" if rider.current_load == 0 else "busy"
                rider.last_seen = order.updated_at
                db.add(rider)

    db.commit()
    db.refresh(order)

    # Free rider capacity when an order leaves the rider's hands
    if next_status in ("DELIVERED", "CANCELLED") and order.rider_id:
        release_rider_capacity(db, order.rider_id)

    # When READY, enqueue dispatch (queue-driven, not inside request critical path)
    if next_status == "READY":
        enqueue_dispatch(order.id)

    return OrderOut.model_validate(order)


@router.get("/orders/{order_id}", response_model=OrderOut)
def get_order(order_id: str, db: DbSession, user: CurrentUser):
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="order not found")
    if user["role"] == "customer" and order.customer_id != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your order")
    if user["role"] == "restaurant" and order.restaurant_id != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your order")
    if user["role"] == "rider" and order.rider_id != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your order")
    return OrderOut.model_validate(order)


@router.get("/orders/{order_id}/track")
async def track_order(order_id: str, user: CurrentUser, db: DbSession):
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="order not found")
    if user["role"] == "customer" and order.customer_id != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your order")
    if user["role"] == "restaurant" and order.restaurant_id != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your order")
    if user["role"] == "rider" and order.rider_id != user["sub"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not your order")

    async def event_stream():
        queue = manager.connect(order_id)
        try:
            # Send initial snapshot
            yield f"data: {json.dumps({'event': 'snapshot', 'order_id': order_id, 'status': order.status})}\n\n"
            while True:
                data = await queue.get()
                yield data
        except asyncio.CancelledError:
            pass
        finally:
            manager.disconnect(order_id, queue)

    return StreamingResponse(event_stream(), media_type="text/event-stream")
