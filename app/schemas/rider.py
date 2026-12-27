"""Rider request/response schemas."""
from typing import Optional

from pydantic import BaseModel, Field


class LocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class OfferAccept(BaseModel):
    offer_id: str


class OfferOut(BaseModel):
    offer_id: str
    order_id: str

    model_config = {"from_attributes": True}
