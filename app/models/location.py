"""Rider location history. Append-only; Redis GEO holds the fast live view."""
import uuid
from datetime import datetime, timezone

from sqlmodel import Field, SQLModel


def new_id() -> str:
    return str(uuid.uuid4())


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RiderLocation(SQLModel, table=True):
    __tablename__ = "rider_locations"

    id: str = Field(default_factory=new_id, primary_key=True)
    rider_id: str = Field(index=True)
    lat: float
    lng: float
    ts: str = Field(default_factory=now_iso)
