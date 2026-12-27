"""Order status audit trail. AI support reads this, never invents status."""
import uuid
from datetime import datetime, timezone

from sqlmodel import Field, SQLModel


def new_id() -> str:
    return str(uuid.uuid4())


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class OrderStatusHistory(SQLModel, table=True):
    __tablename__ = "order_status_history"

    id: str = Field(default_factory=new_id, primary_key=True)
    order_id: str = Field(index=True)
    status: str
    changed_at: str = Field(default_factory=now_iso)
