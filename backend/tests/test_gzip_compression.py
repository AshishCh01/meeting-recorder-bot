"""Tests verifying GZipMiddleware compresses large JSON responses but skips SSE & small payloads."""
import uuid

from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.api.auth import get_current_user
from app.db.database import SessionLocal
from app.db.models import Meeting, User
from app.main import app


def test_large_meetings_json_is_gzipped_and_health_stays_uncompressed():
    uid = uuid.uuid4()
    db = SessionLocal()
    try:
        db.add(User(id=uid, email=f"gzip-{uid}@example.com"))
        db.flush()
        for i in range(10):
            db.add(
                Meeting(
                    id=uuid.uuid4(),
                    user_id=uid,
                    meeting_url=f"https://meet.google.com/aaa-bbbb-{i:03d}",
                    title=f"Quarterly Architecture Sync Number {i}",
                    platform="google",
                    status="completed",
                )
            )
        db.commit()
    finally:
        db.close()

    app.dependency_overrides[get_current_user] = lambda: str(uid)
    try:
        client = TestClient(app)
        big = client.get("/meetings", headers={"Accept-Encoding": "gzip"})
        assert big.status_code == 200
        assert len(big.content) >= 1000
        assert big.headers.get("content-encoding") == "gzip"

        small = client.get("/health", headers={"Accept-Encoding": "gzip"})
        assert small.status_code == 200
        assert "content-encoding" not in small.headers
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_sse_event_stream_is_excluded_from_gzip():
    async def sse_gen():
        yield "data: " + ("x" * 2048) + "\n\n"

    app.add_api_route("/__test/sse", lambda: StreamingResponse(sse_gen(), media_type="text/event-stream"), methods=["GET"])
    route = app.router.routes[-1]
    try:
        resp = TestClient(app).get("/__test/sse", headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200
        assert "content-encoding" not in resp.headers
    finally:
        app.router.routes.remove(route)
