"""Order request/response schemas."""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class OrderCreate(BaseModel):
    customer_id: str | None = None
    restaurant_id: str
    total: float = Field(gt=0)
    restaurant_lat: float | None = Field(default=None, ge=-90, le=90)
    restaurant_lng: float | None = Field(default=None, ge=-180, le=180)


class OrderStatusUpdate(BaseModel):
    status: str


class OrderOut(BaseModel):
    id: str
    customer_id: str
    restaurant_id: str
    rider_id: Optional[str]
    status: str
    total: float
    restaurant_lat: Optional[float]
    restaurant_lng: Optional[float]
    paid: bool
    created_at: datetime
    updated_at: datetime
    delivered_at: Optional[datetime] = None

    model_config = {"from_attributes": True}
