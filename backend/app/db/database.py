from datetime import datetime, timezone
import logging
import os
import threading
from sqlalchemy import create_engine, event
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy.pool import QueuePool
from dotenv import load_dotenv

from app.config import IGNORE_DOTENV, settings

logger = logging.getLogger(__name__)

# Skipped under the test suite's opt-out (see IGNORE_DOTENV in app/config.py):
# otherwise this copies every backend/.env key into os.environ, where
# pydantic-settings and any library reading the environment would find them.
if not IGNORE_DOTENV:
    load_dotenv()

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise ValueError("DATABASE_URL is not set in the environment variables.")
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://")


class InstrumentedQueuePool(QueuePool):
    """QueuePool that tracks active waiters and logs pool-exhaustion timeouts."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._metrics_lock = threading.Lock()
        self._waiting = 0
        self._exhaustion_events = 0
        self._last_exhaustion_at: str | None = None
        self._tl = threading.local()

    def _do_get(self):
        if getattr(self._tl, "in_do_get", False):
            return super()._do_get()

        self._tl.in_do_get = True
        might_wait = (
            self._max_overflow > -1
            and self._overflow >= self._max_overflow
            and self._pool.empty()
        )
        if might_wait:
            with self._metrics_lock:
                self._waiting += 1
        try:
            return super()._do_get()
        except PoolTimeoutError:
            with self._metrics_lock:
                self._exhaustion_events += 1
                self._last_exhaustion_at = datetime.now(timezone.utc).isoformat()
                waiting_now = self._waiting
            logger.warning(
                "[db.pool] pool_exhaustion size=%d in_use=%d waiting=%d timeout=%.2fs",
                self.size(),
                self.checkedout(),
                waiting_now,
                self._timeout,
            )
            raise
        finally:
            if might_wait:
                with self._metrics_lock:
                    self._waiting = max(0, self._waiting - 1)
            self._tl.in_do_get = False

    def metrics_snapshot(self) -> dict:
        with self._metrics_lock:
            waiting = self._waiting
            exhaustion_events = self._exhaustion_events
            last_exhaustion_at = self._last_exhaustion_at
        return {
            "pool_size": self.size(),
            "connections_in_use": self.checkedout(),
            "connections_idle": self.checkedin(),
            "overflow": self.overflow(),
            "waiting": waiting,
            "exhaustion_events": exhaustion_events,
            "last_exhaustion_at": last_exhaustion_at,
            "pool_timeout_seconds": self._timeout,
        }


def get_pool_metrics(target_engine=None) -> dict:
    """Return a point-in-time snapshot of SQLAlchemy pool utilization."""
    pool = (target_engine or engine).pool
    if hasattr(pool, "metrics_snapshot"):
        return pool.metrics_snapshot()
    return {
        "pool_size": pool.size(),
        "connections_in_use": pool.checkedout(),
        "connections_idle": pool.checkedin(),
        "overflow": pool.overflow(),
        "waiting": None,
        "exhaustion_events": None,
        "last_exhaustion_at": None,
        "pool_timeout_seconds": getattr(pool, "_timeout", None),
    }


_connect_args = {}
if DATABASE_URL.startswith("postgresql") and settings.db_connect_timeout_seconds > 0:
    _connect_args["connect_timeout"] = settings.db_connect_timeout_seconds

engine = create_engine(
    DATABASE_URL,
    poolclass=InstrumentedQueuePool,
    pool_pre_ping=True,
    pool_recycle=1800,
    # Per process, sized so backend + worker fit under Supabase's
    # 15-connection pooler cap - the budget is next to db_pool_size in
    # config.py. This used to be 10 + 20 overflow: 30 per process, 60 worst
    # case against a cap of 15.
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout_seconds,
    connect_args=_connect_args,
)


@event.listens_for(engine, "connect")
def _apply_statement_timeout(dbapi_connection, _connection_record):
    # Supavisor/PgBouncer silently ignores startup `options=-c statement_timeout=...`,
    # so apply it explicitly via SET on each new physical connection and commit it
    # so subsequent session rollbacks on pool return do not revert it.
    timeout_ms = settings.db_statement_timeout_ms
    if timeout_ms > 0 and engine.dialect.name == "postgresql":
        cur = dbapi_connection.cursor()
        try:
            cur.execute(f"SET statement_timeout = {int(timeout_ms)}")
        finally:
            cur.close()
        if not getattr(dbapi_connection, "autocommit", True):
            dbapi_connection.commit()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
