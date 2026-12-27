"""AI support: grounded answers from real order data via tools; never invents status."""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlmodel import Session, select

from app.api.deps import DbSession
from app.models.order import Order
from app.models.status_history import OrderStatusHistory
from app.models.rider import Rider
from app.models.location import RiderLocation
from app.schemas.support import SupportAsk, SupportAnswer

router = APIRouter()


def _tool_get_order(db: Session, order_id: str) -> dict | None:
    order = db.get(Order, order_id)
    if not order:
        return None
    return {"id": order.id, "status": order.status, "total": order.total, "rider_id": order.rider_id, "paid": order.paid}


def _tool_get_location(db: Session, order_id: str) -> dict | None:
    order = db.get(Order, order_id)
    if not order or not order.rider_id:
        return None
    rider = db.get(Rider, order.rider_id)
    loc = db.exec(select(RiderLocation).where(RiderLocation.rider_id == order.rider_id).order_by(RiderLocation.ts.desc())).first()
    if not rider or not loc:
        return None
    return {"rider_id": order.rider_id, "rider_status": rider.status, "lat": loc.lat, "lng": loc.lng, "ts": loc.ts}


def _tool_get_history(db: Session, order_id: str) -> list[dict]:
    rows = db.exec(select(OrderStatusHistory).where(OrderStatusHistory.order_id == order_id).order_by(OrderStatusHistory.changed_at.asc())).all()
    return [{"status": r.status, "changed_at": r.changed_at} for r in rows]


def _classify_delay(order: dict, location: dict | None, history: list[dict]) -> str | None:
    statuses = [h["status"] for h in history]
    if "DELIVERED" in statuses:
        return None
    if order["status"] == "PLACED":
        if not order["paid"]:
            return "payment_pending"
        return "restaurant_not_accepted"
    if order["status"] == "ACCEPTED":
        return "restaurant_preparing"
    if order["status"] == "READY":
        if not order.get("rider_id"):
            return "no_rider_assigned"
        return "rider_en_route_to_pickup"
    if order["status"] == "PICKED_UP":
        return "rider_en_route_to_delivery"
    if location and location["rider_status"] == "offline":
        return "rider_offline"
    return "unknown"


def _answer(question: str, order: dict, location: dict | None, history: list[dict], delay_reason: str | None) -> str:
    q = question.lower()
    if "where" in q or "location" in q:
        if location:
            return f"Order {order['id']} is {order['status']}. Rider {location['rider_id']} is at {location['lat']}, {location['lng']} (status {location['rider_status']})."
        return f"Order {order['id']} is {order['status']}. No live rider location available yet."
    if "late" in q or "delay" in q:
        if delay_reason:
            return f"Order {order['id']} delay: {delay_reason}. Current status {order['status']}."
        return f"Order {order['id']} shows no delay. Status {order['status']}."
    return f"Order {order['id']} status is {order['status']}."


@router.post("/support/ask", response_model=SupportAnswer)
def support_ask(payload: SupportAsk, db: DbSession):
    order = None
    location = None
    history = []

    if payload.order_id:
        order = _tool_get_order(db, payload.order_id)
        if not order:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="order not found")
        location = _tool_get_location(db, payload.order_id)
        history = _tool_get_history(db, payload.order_id)

    delay_reason = _classify_delay(order or {}, location, history) if order else None
    answer = _answer(payload.question, order or {}, location, history, delay_reason)

    return SupportAnswer(answer=answer, delay_reason=delay_reason)
