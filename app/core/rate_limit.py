"""Rate limiter: fixed-window counter per client key in Redis."""
import time

from app.core.config import get_settings
from app.core.redis_client import get_redis


class RateLimiter:
    def __init__(self, redis_client=None):
        self.r = redis_client or get_redis()

    def is_allowed(self, key: str, limit: int, window_seconds: int = 60) -> bool:
        now = int(time.time())
        window = now // window_seconds
        rkey = f"ratelimit:{key}:{window}"
        count = self.r.incr(rkey)
        if count == 1:
            self.r.expire(rkey, window_seconds + 1)
        return count <= limit


_limiter = RateLimiter()


def client_key(request) -> str:
    """Best-effort client identifier: X-Forwarded-For, then client host."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return "ip:" + forwarded.split(",")[0].strip()
    client = getattr(request, "client", None)
    ip = client.host if client else "unknown"
    return "ip:" + ip
