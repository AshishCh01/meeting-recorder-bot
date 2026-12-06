"""Tests for async monitoring endpoints, DB statement_timeout -> 503, and load shedding."""
import asyncio
import inspect
import threading
import time

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import settings
from app.db.database import SessionLocal
from app.main import DB_BUSY_DETAIL, app, debug_db_pool, health


def test_monitoring_endpoints_are_async():
    assert inspect.iscoroutinefunction(health)
    assert inspect.iscoroutinefunction(debug_db_pool)


def test_default_deadline_and_concurrency_settings():
    assert settings.db_statement_timeout_ms == 5000
    assert settings.db_connect_timeout_seconds == 5
    assert settings.max_concurrent_requests == 64


def test_db_statement_timeout_applied_and_converted_to_503():
    # Commit vs rollback on pool return: a first session that rolls back must not
    # revert _apply_statement_timeout on the reused physical connection.
    first = SessionLocal()
    try:
        first.execute(text("SELECT 1"))
        first.rollback()
    finally:
        first.close()

    db = SessionLocal()
    try:
        timeout_val = db.execute(text("SHOW statement_timeout")).scalar_one()
        assert timeout_val in ("5s", "5000ms")
    finally:
        db.close()

    def slow_query_route():
        s = SessionLocal()
        try:
            s.execute(text("SET LOCAL statement_timeout = 80"))
            s.execute(text("SELECT pg_sleep(1.5)"))
        finally:
            s.close()
        return {"ok": True}

    app.add_api_route("/__test/slow-sql", slow_query_route, methods=["GET"])
    route = app.router.routes[-1]
    try:
        t0 = time.perf_counter()
        resp = TestClient(app, raise_server_exceptions=False).get("/__test/slow-sql")
        elapsed = time.perf_counter() - t0
    finally:
        app.router.routes.remove(route)

    assert resp.status_code == 503
    assert resp.json() == {"detail": DB_BUSY_DETAIL}
    assert resp.headers["retry-after"] == "2"
    assert elapsed < 1.0


def test_load_shedding_returns_fast_503_while_health_stays_200(monkeypatch):
    monkeypatch.setattr(settings, "max_concurrent_requests", 2)
    monkeypatch.setattr(settings, "eval_metrics_enabled", True)

    entered = threading.Event()
    release = threading.Event()
    count_lock = threading.Lock()
    in_flight = 0

    def blocked_route():
        nonlocal in_flight
        with count_lock:
            in_flight += 1
            if in_flight == 2:
                entered.set()
        release.wait(timeout=5.0)
        return {"ok": True}

    app.add_api_route("/__test/held", blocked_route, methods=["GET"])
    route = app.router.routes[-1]

    client = TestClient(app, raise_server_exceptions=False)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(client.get("/__test/held").status_code))
        for _ in range(2)
    ]
    try:
        for t in threads:
            t.start()
        assert entered.wait(timeout=3.0), "Two concurrent requests did not enter handler"

        t0 = time.perf_counter()
        shed_resp = client.get("/__test/held")
        shed_elapsed = time.perf_counter() - t0
        health_resp = client.get("/health")
        pool_resp = client.get("/debug/db-pool")
    finally:
        release.set()
        for t in threads:
            t.join(timeout=3.0)
        app.router.routes.remove(route)

    assert results == [200, 200]
    assert shed_resp.status_code == 503
    assert shed_resp.json() == {"detail": DB_BUSY_DETAIL}
    assert shed_resp.headers["retry-after"] == "2"
    assert shed_elapsed < 0.5
    assert health_resp.status_code == 200
    assert pool_resp.status_code == 200
