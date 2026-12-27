"""Tomato Live load simulator.

End-to-end simulation against the running API:
  100 riders post locations  ->  200 customers place orders  ->
  payments are webhook-paid  ->  restaurants accept + mark READY  ->
  dispatch worker creates offers  ->  riders accept + deliver.

Usage:
    TOMATO_BASE_URL=http://localhost:8000 python scripts/simulate.py \
        [--orders 200] [--riders 100] [--restaurants 5] [--concurrency 64]

Prereqs:
  * API server running (uvicorn app.main:app or docker compose up)
  * Redis + Postgres reachable (env DATABASE_URL / REDIS_URL)
  * No ENABLE_EVAL needed: actors are registered via /api/auth/register

The script spawns the dispatch worker subprocess itself and kills it at the end.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

import httpx

BASE = os.environ.get("TOMATO_BASE_URL", "http://localhost:8000").rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
CENTER_LAT, CENTER_LNG = 40.7128, -74.0060  # NYC, all riders/orders within 50 km radius
PASSWORD = "simulator-password"

STATUSES = ("PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED")


class Actor:
    def __init__(self, aid: str, role: str, token: str):
        self.id = aid
        self.role = role
        self.token = token


async def _req(client, method, path, *, retries=3, **kw) -> httpx.Response:
    last = None
    for attempt in range(retries + 1):
        r = await client.request(method, f"{BASE}{path}", **kw)
        if r.status_code < 500:
            return r
        last = r
        await asyncio.sleep(0.5 * (attempt + 1))
    return last  # caller raises


async def register(client: httpx.AsyncClient, role: str, email: str) -> Actor:
    r = await _req(client, "POST", "/api/auth/register",
                   json={"email": email, "password": PASSWORD, "role": role})
    if r.status_code == 409:
        pass  # re-run against same DB: actor already exists
    else:
        r.raise_for_status()
    token = r.json()["access_token"]
    me = await _req(client, "GET", "/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    me.raise_for_status()
    return Actor(me.json()["sub"], role, token)


async def bootstrap(client: httpx.AsyncClient, riders: int, restaurants: int, customers: int):
    run = uuid.uuid4().hex[:8]

    async def one(role: str, i: int):
        return await register(
            client, role, f"sim-{role}-{i}-{run}@example.com"
        )

    jobs = (
        [("rider", i) for i in range(riders)]
        + [("restaurant", i) for i in range(restaurants)]
        + [("customer", i) for i in range(customers)]
    )
    actors = await asyncio.gather(*[one(role, i) for role, i in jobs])
    return [a for a in actors if a.role == "rider"], [a for a in actors if a.role == "restaurant"], [a for a in actors if a.role == "customer"]


async def post_location(client, rider: Actor, lat: float, lng: float):
    r = await _req(client, "POST", f"/api/riders/{rider.id}/location",
                   json={"lat": lat, "lng": lng},
                   headers={"Authorization": f"Bearer {rider.token}"})
    r.raise_for_status()


def webhook_signature(ts: str, body: bytes) -> str:
    mac = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


async def pay_order(client, order_id: str, amount: float):
    body = json.dumps(
        {"id": f"evt-sim-{order_id}", "type": "payment.succeeded",
         "data": {"order_id": order_id, "amount": amount}}
    ).encode()
    ts = str(int(time.time()))
    r = await _req(client, "POST", f"{BASE}/api/payments/webhook",
                   content=body,
                   headers={"Content-Type": "application/json", "X-Signature": webhook_signature(ts, body)})
    r.raise_for_status()


async def set_status(client, token: str, order_id: str, status: str):
    r = await _req(client, "POST", f"{BASE}/api/orders/{order_id}/status",
                   json={"status": status},
                   headers={"Authorization": f"Bearer {token}"})
    r.raise_for_status()


async def accept_offer_sim(client, rider: Actor, offer_id: str) -> bool:
    """Accept one offer. False = already taken or expired, rider moves on."""
    r = await _req(
        client,
        "POST",
        f"{BASE}/api/riders/{rider.id}/offers/{offer_id}/accept",
        headers={"Authorization": f"Bearer {rider.token}"},
    )
    if r.status_code in (409, 410):
        return False  # another rider took it, or it expired
    r.raise_for_status()
    return True


async def rider_work(client, rider: Actor, stop: asyncio.Event, delivered: list, lock: asyncio.Lock):
    """Poll for offers, accept, then mark picked up + delivered."""
    consecutive_empty = 0
    while not stop.is_set() and consecutive_empty < 15:
        r = await client.get(
            f"{BASE}/api/riders/{rider.id}/offers",
            headers={"Authorization": f"Bearer {rider.token}"},
        )
        if r.status_code != 200:
            await asyncio.sleep(0.5)
            consecutive_empty += 1
            continue
        offers = r.json().get("offers", [])
        if not offers:
            consecutive_empty += 1
            await asyncio.sleep(0.5)
            continue
        consecutive_empty = 0
        offer = offers[0]  # nearest-first from dispatch
        if not await accept_offer_sim(client, rider, offer["offer_id"]):
            continue  # offer gone; poll again
        await set_status(client, rider.token, offer["order_id"], "PICKED_UP")
        await set_status(client, rider.token, offer["order_id"], "DELIVERED")
        async with lock:
            delivered.append(offer["order_id"])


async def main() -> None:
    ap = argparse.ArgumentParser(description="Tomato Live load simulator")
    ap.add_argument("--orders", type=int, default=200)
    ap.add_argument("--riders", type=int, default=100)
    ap.add_argument("--restaurants", type=int, default=5)
    ap.add_argument("--concurrency", type=int, default=24)
    ap.add_argument("--no-worker", action="store_true", help="don't spawn dispatch worker; run it yourself")
    args = ap.parse_args()

    sem = asyncio.Semaphore(args.concurrency)

    async def guarded(coro):
        async with sem:
            return await coro

    limits = httpx.Limits(max_connections=200)
    timeout = httpx.Timeout(60.0, connect=10.0)
    async with httpx.AsyncClient(base_url=BASE, limits=limits, timeout=timeout) as client:
        riders, restaurants, customers = await bootstrap(client, args.riders, args.restaurants, args.orders)
        print(f"bootstrapped {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers")

        # 1. Riders go online with locations near the center
        jitter = lambda: random.uniform(-0.05, 0.05)  # ~5 km max
        await asyncio.gather(*[
            guarded(post_location(client, r, CENTER_LAT + jitter(), CENTER_LNG + jitter()))
            for r in riders
        ])
        print("riders online")

        # 2. Customers place orders
        orders = []
        for i, customer in enumerate(customers):
            rest = restaurants[i % len(restaurants)]
            total = round(random.uniform(10, 50), 2)
            r = await client.post(
                f"{BASE}/api/orders",
                json={
                    "restaurant_id": rest.id,
                    "total": total,
                    "restaurant_lat": CENTER_LAT,
                    "restaurant_lng": CENTER_LNG,
                },
                headers={
                    "Authorization": f"Bearer {customer.token}",
                    "Idempotency-Key": f"sim-{uuid.uuid4().hex}",
                },
            )
            r.raise_for_status()
            orders.append({"id": r.json()["id"], "customer": customer, "restaurant": rest, "total": total})
        print(f"placed {len(orders)} orders")

        # 3. Dispatch worker (spawned here so the script is self-contained)
        worker = None
        if not args.no_worker:
            worker = subprocess.Popen(
                [sys.executable, "app/worker/dispatch_worker.py"],
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                env=os.environ,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            print("dispatch worker started")

        try:
            # 4. Pay every order via HMAC webhook
            await asyncio.gather(*[
                guarded(pay_order(client, o["id"], o["total"])) for o in orders
            ])
            print("orders paid")

            # 5. Restaurants ACCEPTED -> READY (READY enqueues dispatch)
            for o in orders:
                await guarded(set_status(client, o["restaurant"].token, o["id"], "ACCEPTED"))
                await guarded(set_status(client, o["restaurant"].token, o["id"], "READY"))
            print("orders accepted + READY, dispatch enqueued")

            # 6. Riders accept offers and deliver
            stop = asyncio.Event()
            delivered: list = []
            lock = asyncio.Lock()
            await asyncio.gather(*[rider_work(client, r, stop, delivered, lock) for r in riders])
            stop.set()
            print(f"riders finished: {len(delivered)} delivered")

            # 7. Report: fetch every order via an admin actor
            admin = await register(client, "admin", f"sim-admin-{uuid.uuid4().hex[:8]}@tomato.test")
            counts = {s: 0 for s in STATUSES}
            rider_deliveries = {}
            for o in orders:
                r = await client.get(
                    f"{BASE}/api/orders/{o['id']}",
                    headers={"Authorization": f"Bearer {admin.token}"},
                )
                r.raise_for_status()
                status = r.json()["status"]
                counts[status] = counts.get(status, 0) + 1
            print("RESULT:")
            print(json.dumps({"orders": len(orders), "status_counts": counts}, indent=2))
            if counts.get("DELIVERED", 0) != len(orders):
                print("NOTE: not all orders delivered (offers expired / riders at capacity).", file=sys.stderr)
                sys.exit(1)
        finally:
            if worker:
                worker.terminate()
                try:
                    worker.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    worker.kill()


if __name__ == "__main__":
    asyncio.run(main())
