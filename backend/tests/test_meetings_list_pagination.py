"""Tests for GET /meetings list field projection and pagination (limit/offset)."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.auth import get_current_user
from app.db.database import SessionLocal
from app.db.models import Meeting, User
from app.main import app


@pytest.fixture
def auth_user():
    uid = uuid.uuid4()
    db = SessionLocal()
    try:
        db.add(User(id=uid, email=f"list-test-{uid}@example.com"))
        db.commit()
    finally:
        db.close()

    app.dependency_overrides[get_current_user] = lambda: str(uid)
    try:
        yield uid
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _seed_meetings(user_id: uuid.UUID, count: int, with_transcript: bool = True) -> list[str]:
    base = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    ids: list[str] = []
    db = SessionLocal()
    try:
        for i in range(count):
            mid = uuid.uuid4()
            ids.append(str(mid))
            db.add(
                Meeting(
                    id=mid,
                    user_id=user_id,
                    meeting_url=f"https://meet.google.com/abc-defg-{i:03d}",
                    title=f"Meeting {i}",
                    platform="google",
                    status="completed",
                    duration_seconds=600 + i,
                    transcript=(
                        {"summary": f"Full transcript summary {i}", "conversation": [{"text": "hi"}]}
                        if with_transcript
                        else None
                    ),
                    created_at=base + timedelta(minutes=i),
                )
            )
        db.commit()
    finally:
        db.close()
    # Return newest-first IDs to match expected ordering
    return list(reversed(ids))


def test_list_meetings_omits_transcript_while_detail_keeps_it(auth_user):
    ordered_ids = _seed_meetings(auth_user, 2, with_transcript=True)
    client = TestClient(app)

    list_resp = client.get("/meetings")
    assert list_resp.status_code == 200
    items = list_resp.json()
    assert isinstance(items, list)
    assert len(items) == 2
    for item in items:
        assert "transcript" not in item
        assert set(["id", "title", "meeting_url", "platform", "status", "duration_seconds", "created_at"]).issubset(
            item.keys()
        )

    detail_resp = client.get(f"/meetings/{ordered_ids[0]}")
    assert detail_resp.status_code == 200
    assert detail_resp.json()["transcript"]["summary"] == "Full transcript summary 1"


def test_list_meetings_supports_limit_and_offset(auth_user):
    ordered_ids = _seed_meetings(auth_user, 5, with_transcript=False)
    client = TestClient(app)

    p1 = client.get("/meetings", params={"limit": 2, "offset": 0})
    p2 = client.get("/meetings", params={"limit": 2, "offset": 2})
    p3 = client.get("/meetings", params={"limit": 2, "offset": 4})

    assert p1.status_code == p2.status_code == p3.status_code == 200
    assert [m["id"] for m in p1.json()] == ordered_ids[0:2]
    assert [m["id"] for m in p2.json()] == ordered_ids[2:4]
    assert [m["id"] for m in p3.json()] == ordered_ids[4:5]

    assert client.get("/meetings", params={"limit": 0}).status_code == 422
    assert client.get("/meetings", params={"offset": -1}).status_code == 422


def test_list_meetings_default_limit_caps_large_sets(auth_user):
    _seed_meetings(auth_user, 105, with_transcript=False)
    client = TestClient(app)

    default_resp = client.get("/meetings")
    assert default_resp.status_code == 200
    assert len(default_resp.json()) == 100

    tail_resp = client.get("/meetings", params={"limit": 100, "offset": 100})
    assert tail_resp.status_code == 200
    assert len(tail_resp.json()) == 5
