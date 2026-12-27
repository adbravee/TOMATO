"""Eval actors test hook schema."""
from pydantic import BaseModel


class Near(BaseModel):
    lat: float
    lng: float


class EvalActorsIn(BaseModel):
    riders: int
    restaurants: int
    customers: int
    near: Near
    rider_capacity: int = 2


class ActorOut(BaseModel):
    id: str
    token: str
    capacity: int | None = None


class EvalActorsOut(BaseModel):
    riders: list[ActorOut]
    restaurants: list[ActorOut]
    customers: list[ActorOut]
