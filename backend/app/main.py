import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeoutError
from app.config import settings
from app.api import ask, billing, calendar, chat, meetings, users, webhooks
from app.db.database import SessionLocal, get_pool_metrics
from app.services.watchdog import sweep_stale_meetings
from app.services.scheduler import trigger_due_meetings
from app.billing.service import expire_due_subscriptions
from app.services import rate_limit
from app.observability import configure_logging, init_sentry

# Phase A4. Before anything else in the process does any work: configure_logging
# gives the root logger a handler (uvicorn only configures its own uvicorn.*
# loggers, so without this every logger.info below is dropped), and init_sentry
# is a no-op unless SENTRY_DSN is set. Neither can fail the boot.
configure_logging()
init_sentry("api")

logger = logging.getLogger(__name__)


def _run_with_session(work):
    """
    Runs a sync sweep with a Session created and closed on the same thread.

    The session must not be opened on the event loop thread and closed there
    around an `await`: asyncio.to_thread cannot cancel the worker thread, so
    on shutdown the await raises CancelledError while the sweep is still
    running, and a `finally: db.close()` then closes the Session from the loop
    thread while the worker is mid-query. SQLAlchemy Sessions aren't
    thread-safe, and that raced close surfaced as
    "IllegalStateChangeError: Method 'close()' can't be called here".
    Owning the whole lifecycle inside the worker removes the interleaving.
    """
    db = SessionLocal()
    try:
        work(db)
    finally:
        db.close()


async def _watchdog_loop():
    interval_seconds = settings.watchdog_sweep_interval_minutes * 60
    while True:
        try:
            # Run the sync SQLAlchemy sweep off the event loop thread, same
            # reasoning FastAPI already applies to sync route handlers - this
            # loop runs on the loop thread directly since it's a plain
            # asyncio.create_task, not a request.
            await asyncio.to_thread(_run_with_session, sweep_stale_meetings)
        except asyncio.CancelledError:
            # Normal shutdown - stop quietly rather than logging a traceback.
            raise
        except OperationalError as e:
            # DB connectivity blips (e.g. transient DNS resolution
            # failures reaching the Supabase pooler) are expected and
            # self-heal on the next sweep - a one-line warning is enough,
            # a full traceback every interval is just noise.
            logger.warning("[watchdog] sweep failed: DB connection error (%s) - will retry next cycle", e)
        except Exception:
            logger.exception("[watchdog] sweep failed")
        await asyncio.sleep(interval_seconds)


async def _scheduler_loop():
    interval_seconds = settings.scheduler_sweep_interval_minutes * 60
    while True:
        try:
            await asyncio.to_thread(_run_with_session, trigger_due_meetings)
        except asyncio.CancelledError:
            raise
        except OperationalError as e:
            logger.warning("[scheduler] sweep failed: DB connection error (%s) - will retry next cycle", e)
        except Exception:
            logger.exception("[scheduler] sweep failed")
        await asyncio.sleep(interval_seconds)


async def _billing_expiry_loop():
    """
    Moves elapsed subscriptions to "expired" and their users back to free.

    Tidying, not enforcement: quota.resolve() already treats an elapsed period
    as free at read time, so if this loop never runs nobody keeps a plan they
    have not paid for - users.plan and the subscription status just stay stale
    on the billing page. That is why the interval is an hour rather than
    minutes, and why a failure here is a warning and not an alert.
    """
    interval_seconds = 3600
    while True:
        try:
            await asyncio.to_thread(_run_with_session, expire_due_subscriptions)
        except asyncio.CancelledError:
            raise
        except OperationalError as e:
            logger.warning("[billing] expiry sweep failed: DB connection error (%s) - will retry next cycle", e)
        except Exception:
            logger.exception("[billing] expiry sweep failed")
        await asyncio.sleep(interval_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = []
    if settings.watchdog_enabled:
        tasks.append(asyncio.create_task(_watchdog_loop()))
    if settings.calendar_scheduler_enabled:
        tasks.append(asyncio.create_task(_scheduler_loop()))
    # Only worth running where subscriptions can exist at all.
    if settings.billing_enabled:
        tasks.append(asyncio.create_task(_billing_expiry_loop()))
    yield
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(asyncio.CancelledError):
            await task
    # The rate limiter opens its Redis client lazily on the first limited
    # request and keeps it for the life of the loop; close it rather than
    # leaving the pool for the OS to tear down on every deploy.
    await rate_limit.aclose()


app = FastAPI(title="Meeting Recorder API", lifespan=lifespan)


cors_origins = [settings.frontend_origin]
if settings.environment == "development":
    cors_origins += ["http://localhost:5173", "http://127.0.0.1:5173"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,       # <-- Added this for auth compatibility
    allow_methods=["*"],
    allow_headers=["*"],
)

# Database saturation is a 503, not a 500. It has two shapes, and a request
# can hit either depending on where the ceiling is met:
#
# - PoolTimeoutError: this process's pool (db_pool_size in config.py) had no
#   free connection within db_pool_timeout_seconds. The normal shape now that
#   the pool fits under the pooler's cap - demand queues here, not at Postgres.
# - OperationalError carrying EMAXCONNSESSION: Supabase's pooler refused the
#   connection outright because the project's 15 were taken - by another
#   process, a migration, or a psql session outside this budget.
#
# A caller can retry a 503; a 500 with a traceback looks like a bug. This is
# app-level rather than in get_db() because get_db() never touches the
# database - the connection is taken lazily on a route's first query.
DB_BUSY_DETAIL = "The service is busy right now. Please try again in a few seconds."
_MONITORING_PATHS = frozenset({"/health", "/debug/db-pool"})


class _ConcurrencyLimitMiddleware:
    """Pure-ASGI load shedding for excess in-flight HTTP requests."""

    def __init__(self, app_inner):
        self.app = app_inner
        self._in_flight = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") in _MONITORING_PATHS:
            await self.app(scope, receive, send)
            return

        limit = settings.max_concurrent_requests
        if limit > 0 and self._in_flight >= limit:
            body = json.dumps({"detail": DB_BUSY_DETAIL}).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 503,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"retry-after", b"2"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return

        self._in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self._in_flight -= 1


app.add_middleware(GZipMiddleware, minimum_size=settings.gzip_minimum_size)
app.add_middleware(_ConcurrencyLimitMiddleware)


def _db_busy(reason: str, exc: Exception) -> JSONResponse:
    logger.warning("[db] %s - returning 503: %s", reason, exc)
    return JSONResponse(
        status_code=503,
        content={"detail": DB_BUSY_DETAIL},
        headers={"Retry-After": "2"},
    )


def _is_db_busy_error(exc: Exception) -> bool:
    orig = getattr(exc, "orig", exc)
    if isinstance(orig, psycopg.errors.QueryCanceled):
        return True
    msg = str(exc)
    return "EMAXCONNSESSION" in msg or "statement timeout" in msg.lower()


@app.exception_handler(PoolTimeoutError)
async def _pool_timeout_handler(request: Request, exc: PoolTimeoutError):
    return _db_busy("connection pool checkout timed out", exc)


@app.exception_handler(OperationalError)
async def _sqlalchemy_operational_error_handler(request: Request, exc: OperationalError):
    if _is_db_busy_error(exc):
        return _db_busy("database pooler/statement deadline exceeded", exc)
    # Any other OperationalError (a DNS blip, a dropped connection) is not
    # saturation. Re-raising leaves it exactly as unhandled as before: a 500,
    # a logged traceback, and a Sentry event.
    raise exc


@app.exception_handler(psycopg.OperationalError)
async def _psycopg_operational_error_handler(request: Request, exc: psycopg.OperationalError):
    # SQLAlchemy normally wraps this in its own OperationalError (handled
    # above); this catches the same rejection/timeout if unwrapped.
    if _is_db_busy_error(exc):
        return _db_busy("database pooler/statement deadline exceeded", exc)
    raise exc


@app.exception_handler(psycopg.errors.QueryCanceled)
async def _psycopg_query_canceled_handler(request: Request, exc: psycopg.errors.QueryCanceled):
    return _db_busy("database statement timeout exceeded", exc)


app.include_router(meetings.router)
app.include_router(webhooks.router)
app.include_router(chat.router)
app.include_router(users.router)
app.include_router(calendar.router)
app.include_router(ask.router)
app.include_router(billing.router)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/debug/db-pool")
async def debug_db_pool():
    if not settings.eval_metrics_enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    return get_pool_metrics()
