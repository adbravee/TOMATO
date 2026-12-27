"""Redis client with in-memory fallback for local dev without a Redis server."""
import json
import math
from typing import Any, Optional

from app.core.config import get_settings


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    R = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


class FakeRedis:
    """Minimal in-memory substitute for the Redis commands we use."""
    def __init__(self):
        self._data: dict[str, Any] = {}
        self._geo: dict[str, list[tuple[float, float, str]]] = {}  # key -> [(lng, lat, member)]
        self._ttl: dict[str, int] = {}
        self._lists: dict[str, list[str]] = {}
        self._channels: dict[str, list] = {}  # channel -> [queues]

    def get(self, key: str) -> Optional[bytes]:
        val = self._data.get(key)
        return val.encode() if isinstance(val, str) else val

    def setex(self, key: str, ttl: int, value: Any) -> None:
        self._data[key] = value if isinstance(value, str) else json.dumps(value)
        self._ttl[key] = ttl

    def expire(self, key: str, ttl: int) -> None:
        self._ttl[key] = ttl

    def geoadd(self, key: str, *values) -> None:
        # values are (lng, lat, member) tuples
        self._geo.setdefault(key, [])
        for v in values:
            lng, lat, member = v
            self._geo[key].append((float(lng), float(lat), str(member)))

    def georadius(self, key: str, lng: float, lat: float, radius: int, unit: str = "m",
                  withdist: bool = False, sort: str = "ASC", count: int = 20):
        pts = self._geo.get(key, [])
        results = []
        for plng, plat, member in pts:
            dist = _haversine_m(lat, lng, plat, plng)
            if dist <= radius:
                if withdist:
                    results.append((member, dist))
                else:
                    results.append(member)
        if sort == "ASC":
            results.sort(key=lambda x: x[1] if withdist else 0)
        return results[:count]

    def rpush(self, key: str, *values) -> int:
        self._lists.setdefault(key, [])
        self._lists[key].extend(values)
        return len(self._lists[key])

    def incr(self, key: str) -> int:
        self._data[key] = int(self._data.get(key, 0) or 0) + 1
        return self._data[key]

    def blpop(self, key: str, timeout: int = 5):
        import time
        deadline = time.time() + timeout
        while time.time() < deadline:
            lst = self._lists.get(key)
            if lst:
                val = lst.pop(0)
                return (key, val)
            time.sleep(0.1)
        return None

    def publish(self, channel: str, message: Any) -> int:
        # In-memory fallback: no subscribers unless SSE manager bridges
        return 0

    def delete(self, *keys) -> int:
        count = 0
        for k in keys:
            if k in self._data:
                del self._data[k]
                count += 1
        return count

    def flushdb(self) -> None:
        self._data.clear()
        self._geo.clear()
        self._ttl.clear()
        self._lists.clear()
        self._channels.clear()


_cached_client = None


def get_redis():
    """Return a real Redis client if reachable, else a shared in-memory FakeRedis.

    Singleton so the idempotency cache and GEO index are shared across requests
    when running without a real Redis server (local dev / tests).
    """
    global _cached_client
    if _cached_client is not None:
        return _cached_client
    import redis as redis_lib
    settings = get_settings()
    try:
        client = redis_lib.Redis.from_url(settings.redis_url)
        client.ping()
        _cached_client = client
        return client
    except Exception:
        _cached_client = FakeRedis()
        return _cached_client
