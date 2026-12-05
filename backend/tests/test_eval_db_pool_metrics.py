"""Tests for Phase 0 DB pool metrics and pool-exhaustion logging (step 5b)."""
import logging
import threading
import time

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.config import settings
from app.db.database import InstrumentedQueuePool, engine, get_pool_metrics
from app.main import app


def test_debug_db_pool_is_disabled_by_default():
    client = TestClient(app)
    resp = client.get("/debug/db-pool")
    assert resp.status_code == 404


def test_debug_db_pool_reports_pool_metrics_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "eval_metrics_enabled", True)
    client = TestClient(app)
    resp = client.get("/debug/db-pool")
    assert resp.status_code == 200
    body = resp.json()
    assert body["pool_size"] == settings.db_pool_size
    assert "connections_in_use" in body
    assert "waiting" in body
    assert "exhaustion_events" in body


def test_instrumented_pool_tracks_waiting_and_logs_exhaustion(caplog):
    test_engine = create_engine(
        engine.url,
        poolclass=InstrumentedQueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.3,
    )
    held = test_engine.connect()
    held.execute(text("SELECT 1"))
    observed_waiting = []
    errors = []

    def try_checkout():
        try:
            test_engine.connect()
        except PoolTimeoutError as exc:
            errors.append(exc)

    try:
        with caplog.at_level(logging.WARNING, logger="app.db.database"):
            t = threading.Thread(target=try_checkout)
            t.start()
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                snap = get_pool_metrics(test_engine)
                observed_waiting.append(snap["waiting"])
                if snap["waiting"] > 0:
                    break
                time.sleep(0.01)
            t.join(timeout=2.0)

        snap_after = get_pool_metrics(test_engine)
        assert max(observed_waiting) >= 1
        assert snap_after["waiting"] == 0
        assert snap_after["exhaustion_events"] == 1
        assert len(errors) == 1
        assert any("[db.pool] pool_exhaustion" in r.getMessage() for r in caplog.records)
    finally:
        held.close()
        test_engine.dispose()
