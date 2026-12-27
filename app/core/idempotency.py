"""Idempotency-key store. Prevents duplicate work on client retries."""
import json
from typing import Any, Optional

from app.core.config import get_settings
from app.core.redis_client import get_redis


class IdempotencyStore:
    def __init__(self, redis_client=None):
        self.r = redis_client or get_redis()

    def get(self, key: str) -> Optional[Any]:
        raw = self.r.get(f"idempotency:{key}")
        if raw is None:
            return None
        return json.loads(raw)

    def set(self, key: str, value: Any, ttl_seconds: int = 86400) -> None:
        self.r.setex(f"idempotency:{key}", ttl_seconds, json.dumps(value))
