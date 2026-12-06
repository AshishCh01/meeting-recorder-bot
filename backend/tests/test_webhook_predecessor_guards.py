"""Tests ensuring recording_complete webhook enforces explicit predecessor states."""
import uuid

import pytest
from fastapi.testclient import TestClient

from app.api import webhooks
from app.db.database import SessionLocal
from app.db.models import Meeting
from app.main import app

WEBHOOK_HEADERS = {"Authorization": "Bearer stub-token"}


def _reread(mid: uuid.UUID) -> Meeting:
    db = SessionLocal()
    try:
        return db.query(Meeting).filter(Meeting.id == mid).one()
    finally:
        db.close()


@pytest.mark.parametrize("pre_dispatch_status", ["scheduled", "queued"])
@pytest.mark.parametrize("incoming_status", ["waiting_for_admission", "recording", "completed"])
def test_out_of_order_webhooks_for_pre_dispatch_meetings_are_ignored(
    db, user, monkeypatch, pre_dispatch_status, incoming_status
):
    submitted = []
    signed = []
    monkeypatch.setattr(webhooks, "submit_transcription", lambda mid, path: submitted.append(mid))
    monkeypatch.setattr(webhooks, "get_signed_recording_url", lambda path, *a, **k: signed.append(path) or f"https://signed/{path}")

    meeting = Meeting(
        id=uuid.uuid4(),
        user_id=user.id,
        meeting_url="https://meet.google.com/abc-defg-hij",
        title="Not joined yet",
        platform="google",
        status=pre_dispatch_status,
    )
    db.add(meeting)
    db.commit()

    body = {"user_id": str(user.id), "meeting_id": str(meeting.id), "status": incoming_status}
    if incoming_status == "completed":
        body["recording_path"] = f"{user.id}/{meeting.id}/recording.m4a"
        body["duration_seconds"] = 120

    resp = TestClient(app).post("/webhooks/recording-complete", json=body, headers=WEBHOOK_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["status"] == "ignored"
    assert _reread(meeting.id).status == pre_dispatch_status
    assert submitted == []
    assert signed == []
