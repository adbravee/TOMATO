"""Dispatch worker: standalone process. Pops queue, assigns offers, expires old offers."""
import time

from sqlmodel import Session

from app.core.redis_client import get_redis
from app.db.session import SessionLocal
from app.services.dispatch import create_offers, expire_offers

r = get_redis()


def run():
    print("Dispatch worker starting...")
    while True:
        try:
            # Block until an order is queued
            item = r.blpop("dispatch:queue", timeout=5)
            if item:
                _, order_id = item
                order_id = order_id.decode() if isinstance(order_id, bytes) else order_id
                db = SessionLocal()
                try:
                    create_offers(db, r, order_id)
                finally:
                    db.close()

            # Periodic expiry ticker (every loop iteration is fine for low volume)
            db = SessionLocal()
            try:
                expire_offers(db, r)
            finally:
                db.close()
        except Exception as e:
            print("Worker error:", e)
            time.sleep(1)


if __name__ == "__main__":
    run()
