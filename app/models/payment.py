"""Payment events: idempotent webhook processing."""
import uuid
from datetime import datetime, timezone

from sqlmodel import Field, SQLModel


def new_id() -> str:
    return str(uuid.uuid4())


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class PaymentEvent(SQLModel, table=True):
    __tablename__ = "payment_events"

    id: str = Field(default_factory=new_id, primary_key=True)
    provider_event_id: str = Field(index=True, unique=True)
    order_id: str = Field(index=True)
    type: str  # payment.succeeded | payment.failed
    amount: float
    processed_at: str = Field(default_factory=now_iso)
