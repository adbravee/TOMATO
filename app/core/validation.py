"""Shared input validators."""
import re
from typing import Any

from fastapi import HTTPException, status

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def require_nonempty(value: Any, field: str) -> str:
    if value is None or str(value).strip() == "":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{field} required")
    return str(value).strip()


def require_email(value: Any, field: str = "email") -> str:
    email = require_nonempty(value, field)
    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{field} invalid")
    return email


def require_positive(value: Any, field: str) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{field} must be a number")
    if num <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{field} must be positive")
    return num


def require_lat_lng(lat: Any, lng: Any) -> tuple[float, float]:
    try:
        lat_f, lng_f = float(lat), float(lng)
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="lat and lng must be numbers")
    if not -90 <= lat_f <= 90:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="lat out of range")
    if not -180 <= lng_f <= 180:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="lng out of range")
    return lat_f, lng_f
