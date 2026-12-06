"""Tests verifying NUL (\x00) characters are rejected (HTTP 422) across all text inputs."""
import uuid

import pytest
from fastapi.testclient import TestClient

from app.api.auth import get_current_user
from app.config import settings
from app.db.database import SessionLocal
from app.db.models import AskAiConversation, Meeting, User
from app.main import app

WEBHOOK_HEADERS = {"Authorization": f"Bearer {settings.meeting_bot_bearer_token}"}


@pytest.fixture
def client_with_user(monkeypatch):
    from app.api import ask as ask_api, chat as chat_api, meetings as meetings_api

    monkeypatch.setattr(chat_api, "ask_question", lambda *a, **kw: {"answer": "stub", "session_id": "s", "tools_used": []})
    monkeypatch.setattr(chat_api, "ask_question_stream", lambda *a, **kw: iter([]))
    monkeypatch.setattr(ask_api, "ask_stream", lambda *a, **kw: iter([]))
    monkeypatch.setattr(meetings_api, "trigger_bot_join", lambda *a, **kw: {"status": "joining"})
    uid = uuid.uuid4()
    mid = uuid.uuid4()
    cid = uuid.uuid4()
    db = SessionLocal()
    try:
        db.add(User(id=uid, email=f"nul-{uid}@example.com"))
        db.flush()
        db.add(
            Meeting(
                id=mid,
                user_id=uid,
                meeting_url="https://meet.google.com/abc-defg-hij",
                title="Normal",
                platform="google",
                status="completed",
            )
        )
        db.add(AskAiConversation(id=cid, user_id=uid, title="Ask Chat"))
        db.commit()
    finally:
        db.close()

    app.dependency_overrides[get_current_user] = lambda: str(uid)
    try:
        yield TestClient(app, raise_server_exceptions=False), str(uid), str(mid), str(cid)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_patch_ask_conversation_rejects_nul_byte_with_422(client_with_user):
    client, _uid, _mid, cid = client_with_user
    resp = client.patch(f"/ask/conversations/{cid}", json={"title": "' OR 1=1 --\x00"})
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "endpoint,body_fn",
    [
        ("POST /meetings", lambda uid, mid, cid: ("POST", "/meetings", {"meeting_url": "https://meet.google.com/abc\x00"})),
        ("POST /meetings/{id}/chat", lambda uid, mid, cid: ("POST", f"/meetings/{mid}/chat", {"question": "hi\x00"})),
        ("POST /meetings/{id}/chat (session_id)", lambda uid, mid, cid: ("POST", f"/meetings/{mid}/chat", {"question": "ok", "session_id": "s\x00"})),
        ("POST /meetings/{id}/chat/stream", lambda uid, mid, cid: ("POST", f"/meetings/{mid}/chat/stream", {"question": "hi\x00"})),
        ("POST /ask/conversations/{id}/stream (question)", lambda uid, mid, cid: ("POST", f"/ask/conversations/{cid}/stream", {"question": "q\x00"})),
        ("POST /ask/conversations/{id}/stream (timezone)", lambda uid, mid, cid: ("POST", f"/ask/conversations/{cid}/stream", {"question": "q", "timezone": "UTC\x00"})),
        ("PATCH /users/me (bot_display_name)", lambda uid, mid, cid: ("PATCH", "/users/me", {"bot_display_name": "Bot\x00Name"})),
        ("PATCH /users/me (ask_ai_instructions)", lambda uid, mid, cid: ("PATCH", "/users/me", {"ask_ai_instructions": "Be brief\x00"})),
        ("POST /billing/orders", lambda uid, mid, cid: ("POST", "/billing/orders", {"plan": "pro\x00", "seats": 1})),
        ("POST /billing/verify", lambda uid, mid, cid: ("POST", "/billing/verify", {"razorpay_order_id": "ord\x00", "razorpay_payment_id": "pay_1", "razorpay_signature": "sig_1"})),
    ],
)
def test_all_authenticated_text_inputs_reject_nul_bytes_with_422(client_with_user, endpoint, body_fn):
    client, uid, mid, cid = client_with_user
    method, path, payload = body_fn(uid, mid, cid)
    resp = client.request(method, path, json=payload)
    assert resp.status_code == 422, f"{endpoint} returned {resp.status_code}: {resp.text}"


def test_webhook_rejects_nul_bytes_with_422(client_with_user):
    client, uid, mid, _cid = client_with_user
    resp = client.post(
        "/webhooks/recording-complete",
        headers=WEBHOOK_HEADERS,
        json={"user_id": uid, "meeting_id": mid, "status": "failed", "error_message": "err\x00msg"},
    )
    assert resp.status_code == 422
