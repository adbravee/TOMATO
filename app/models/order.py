"""Order table with state machine."""
import uuid
from datetime import datetime, timezone

from sqlmodel import Field, SQLModel


def new_id() -> str:
    return str(uuid.uuid4())


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Order(SQLModel, table=True):
    __tablename__ = "orders"

    id: str = Field(default_factory=new_id, primary_key=True)
    customer_id: str = Field(index=True)
    restaurant_id: str = Field(index=True)
    rider_id: str | None = Field(default=None, index=True)
    status: str = Field(index=True)  # PLACED | ACCEPTED | READY | PICKED_UP | DELIVERED | CANCELLED
    total: float
    restaurant_lat: float | None = Field(default=None)
    restaurant_lng: float | None = Field(default=None)
    idempotency_key: str | None = Field(default=None, index=True, unique=True)
    paid: bool = Field(default=False)  # only true after payment webhook succeeds
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)
    delivered_at: str | None = Field(default=None)
