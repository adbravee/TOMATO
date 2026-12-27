"""Eval actors test hook: seed riders/restaurants/customers with tokens. Gated behind ENABLE_EVAL."""
import secrets
from fastapi import APIRouter, HTTPException, status

from app.core.config import get_settings
from app.schemas.eval import EvalActorsIn, EvalActorsOut, ActorOut

router = APIRouter()


@router.post("/eval/actors", response_model=EvalActorsOut)
def eval_actors(payload: EvalActorsIn):
    settings = get_settings()
    if not settings.enable_eval:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="eval hook disabled")

    riders = [ActorOut(id=f"rider-{i}", token=secrets.token_urlsafe(16), capacity=payload.rider_capacity) for i in range(payload.riders)]
    restaurants = [ActorOut(id=f"restaurant-{i}", token=secrets.token_urlsafe(16)) for i in range(payload.restaurants)]
    customers = [ActorOut(id=f"customer-{i}", token=secrets.token_urlsafe(16)) for i in range(payload.customers)]
    return EvalActorsOut(riders=riders, restaurants=restaurants, customers=customers)
