"""Rider table: capacity, current load, online/offline/busy, last seen."""
import uuid
from datetime import datetime, timezone

from sqlmodel import Field, SQLModel


def new_id() -> str:
    return str(uuid.uuid4())


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Rider(SQLModel, table=True):
    __tablename__ = "riders"

    id: str = Field(default_factory=new_id, primary_key=True)
    user_id: str = Field(index=True, unique=True)
    capacity: int = Field(default=2)
    current_load: int = Field(default=0)
    status: str = Field(index=True, default="online")  # online | offline | busy
    last_seen: str = Field(default_factory=now_iso)
    lat: float | None = Field(default=None)
    lng: float | None = Field(default=None)
