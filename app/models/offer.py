"""Dispatch offers: order offered to a rider, 30s accept window."""
import uuid
from datetime import datetime, timezone

from sqlmodel import Field, SQLModel


def new_id() -> str:
    return str(uuid.uuid4())


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Offer(SQLModel, table=True):
    __tablename__ = "offers"

    id: str = Field(default_factory=new_id, primary_key=True)
    order_id: str = Field(index=True)
    rider_id: str = Field(index=True)
    status: str = Field(index=True, default="pending")  # pending | accepted | expired | rejected
    created_at: str = Field(default_factory=now_iso)
    expires_at: str
