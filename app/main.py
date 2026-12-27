"""App factory: routers, middleware, error handlers. /docs auto from FastAPI."""
import threading

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import get_settings
from app.core.errors import AppError, app_error_handler
from app.core.rate_limit import RateLimiter, client_key
from app.api.v1.endpoints import auth, orders, riders, payments, support, eval as eval_endpoints
from app.worker.dispatch_worker import run as run_worker

settings = get_settings()
limiter = RateLimiter()

app = FastAPI(title="Tomato Live Backend", version="1.0.0")


@app.on_event("startup")
def _maybe_start_inline_worker():
    """Run the dispatch worker inside this process when no separate worker service exists
    (single-container free deploys). Set INLINE_DISPATCH_WORKER=1 to enable."""
    if settings.inline_dispatch_worker:
        thread = threading.Thread(target=run_worker, daemon=True)
        thread.start()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_EXEMPT_PATHS = {"/health", "/docs", "/openapi.json", "/favicon.ico"}


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    if request.url.path in _EXEMPT_PATHS:
        return await call_next(request)
    key = client_key(request)
    if not limiter.is_allowed(key, settings.rate_limit_requests_per_min):
        return JSONResponse(
            status_code=429,
            content={"error": "rate_limited", "message": "too many requests", "detail": None},
        )
    return await call_next(request)

app.add_exception_handler(AppError, app_error_handler)

app.include_router(auth.router, prefix="/api")
app.include_router(orders.router, prefix="/api")
app.include_router(riders.router, prefix="/api")
app.include_router(payments.router, prefix="/api")
app.include_router(support.router, prefix="/api")
app.include_router(eval_endpoints.router, prefix="/api")


@app.get("/health")
def health():
    return {"status": "ok"}
