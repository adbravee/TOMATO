"""Application configuration. All values come from environment; secrets never hardcoded."""
from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_env: str = "production"
    port: int = 8000

    database_url: str
    redis_url: str

    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60

    webhook_secret: str
    webhook_replay_window_seconds: int = 300

    enable_eval: bool = False
    rider_offline_seconds: int = 60
    offer_ttl_seconds: int = 30

    # Rate limiting (requests per minute per client key)
    rate_limit_requests_per_min: int = 120

    # Run the dispatch worker inside the app process (single-container deploys,
    # e.g. Render free tier). Set INLINE_DISPATCH_WORKER=1 to enable.
    inline_dispatch_worker: bool = False

    # Surge dispatch: ready orders per available rider above this = surge
    surge_threshold: float = 2.0
    surge_radius_multiplier: float = 2.0

    # Order batching: combine up to N nearby orders on one rider
    batch_enabled: bool = True
    batch_max_orders: int = 2
    batch_max_distance_m: int = 2000  # restaurants within 2 km can batch

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
