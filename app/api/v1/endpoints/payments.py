"""Payment webhook: verify HMAC signature, idempotent processing, mark order paid."""
import hmac
import hashlib
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException, Request, status
from sqlmodel import Session, select

from app.api.deps import DbSession
from app.core.config import get_settings
from app.models.order import Order
from app.models.payment import PaymentEvent
from app.services.dispatch import enqueue_dispatch

router = APIRouter()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _verify_signature(raw_body: bytes, signature: str | None, secret: str) -> bool:
    if not signature:
        return False
    try:
        parts = {}
        for item in signature.split(","):
            k, v = item.split("=", 1)
            parts[k.strip()] = v.strip()
        t = parts.get("t", "")
        v1 = parts.get("v1", "")
        if not t or not v1:
            return False
        # Replay guard: reject if timestamp older than window
        now = int(datetime.now(timezone.utc).timestamp())
        if abs(now - int(t)) > get_settings().webhook_replay_window_seconds:
            return False
        expected = hmac.new(
            secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, v1)
    except (ValueError, KeyError):
        return False


@router.post("/payments/webhook", status_code=status.HTTP_200_OK)
async def payment_webhook(
    request: Request,
    db: DbSession,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
):
    settings = get_settings()
    raw_body = await request.body()

    if not _verify_signature(raw_body, x_signature, settings.webhook_secret):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid signature")

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid json")

    event_id = payload.get("id")
    event_type = payload.get("type")
    data = payload.get("data", {})
    order_id = data.get("order_id")
    amount = data.get("amount")

    if not event_id or not order_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="missing event id or order_id")

    # Idempotency: already-processed events are acked with 200
    existing = db.exec(select(PaymentEvent).where(PaymentEvent.provider_event_id == event_id)).first()
    if existing:
        return {"status": "already processed"}

    db.add(PaymentEvent(
        id=str(__import__("uuid").uuid4()),
        provider_event_id=event_id,
        order_id=order_id,
        type=event_type,
        amount=float(amount) if amount else 0.0,
    ))

    if event_type == "payment.succeeded":
        order = db.get(Order, order_id)
        if order:
            order.paid = True
            db.add(order)
            # Order can now be accepted; if READY, dispatch can proceed
            if order.status == "READY":
                enqueue_dispatch(order_id)

    db.commit()
    return {"status": "ok"}
