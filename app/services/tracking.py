"""Live tracking: SSE connections per order, Redis pub/sub broadcast, ETA."""
import asyncio
import json
import math
from typing import Any, Dict, List

from fastapi import WebSocket, WebSocketDisconnect

from app.core.config import get_settings


class ConnectionManager:
    """Holds open SSE response queues per order_id. Broadcasts events to subscribers."""
    def __init__(self):
        self.connections: Dict[str, List[asyncio.Queue]] = {}

    def connect(self, order_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self.connections.setdefault(order_id, []).append(queue)
        return queue

    def disconnect(self, order_id: str, queue: asyncio.Queue):
        queues = self.connections.get(order_id, [])
        if queue in queues:
            queues.remove(queue)
        if not queues:
            self.connections.pop(order_id, None)

    def broadcast(self, order_id: str, event: dict):
        payload = f"data: {json.dumps(event)}\n\n"
        queues = self.connections.get(order_id, [])
        dead = []
        for q in queues:
            try:
                q.put_nowait(payload)
            except Exception:
                dead.append(q)
        for q in dead:
            self.disconnect(order_id, q)


manager = ConnectionManager()


def publish_tracking(r: Any, order_id: str, event: dict):
    """Publish to Redis channel + in-memory SSE queues so clients get live updates."""
    r.publish(f"order:tracking:{order_id}", json.dumps(event))
    manager.broadcast(order_id, event)


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in meters between two points."""
    R = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def eta_seconds(distance_m: float, speed_mps: float = 4.17) -> int:
    """ETA = distance / assumed rider speed (~15 km/h)."""
    if distance_m <= 0:
        return 0
    return int(distance_m / speed_mps)
