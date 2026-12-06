"""STUB: Recorder service stub for Phase 2 backend API benchmarking.

Never launches a browser, never joins a real call, never records audio, and never
fires webhooks. Used strictly so POST /meetings and worker bot dispatch can be
benchmarked safely without starting real recorder sessions (Plan 6.2 & Safety S5).
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
ENV_ROOT = (
    Path(os.environ["MEETIQ_SUT_DIR"])
    if os.environ.get("MEETIQ_SUT_DIR")
    else (ROOT if (ROOT / "backend" / ".env").exists() else Path(r"E:\meeting-recorder-bot"))
)


def _load_expected_bearer() -> str:
    env_tok = os.environ.get("MEETING_BOT_BEARER_TOKEN") or os.environ.get("BEARER_TOKEN")
    if env_tok:
        return env_tok
    backend_env = ENV_ROOT / "backend" / ".env"
    if backend_env.exists():
        for raw in backend_env.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and line.startswith("MEETING_BOT_BEARER_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


class _StubState:
    def __init__(self, bearer_token: str, max_capacity: int = 1000, session_seconds: float = 0.0) -> None:
        self.bearer_token = bearer_token
        self.max_capacity = max_capacity
        self.session_seconds = session_seconds
        self.lock = threading.Lock()
        self.active_sessions: dict[str, float] = {}
        self.peak_active = 0
        self.over_assignments = 0
        self.join_history: list[dict[str, Any]] = []
        self.counts = {"health": 0, "capacity": 0, "join": 0, "join_409": 0, "stop": 0, "unauthorized": 0}

    def prune_locked(self) -> None:
        if self.session_seconds <= 0:
            return
        now = time.monotonic()
        expired = [mid for mid, exp in self.active_sessions.items() if exp <= now]
        for mid in expired:
            del self.active_sessions[mid]


def _make_handler(state: _StubState):
    class RecorderStubHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return  # silence noisy stdout under load

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                return {}

        def _check_auth(self, body: dict[str, Any] | None = None) -> bool:
            if not state.bearer_token:
                return True
            auth = self.headers.get("Authorization", "")
            provided = auth[7:] if auth.lower().startswith("bearer ") else ""
            if not provided and body:
                provided = str(body.get("bearerToken") or "")
            ok = bool(provided) and hmac.compare_digest(
                provided.encode("utf-8"), state.bearer_token.encode("utf-8")
            )
            if not ok:
                with state.lock:
                    state.counts["unauthorized"] += 1
                self._send_json(401, {"error": "Invalid bearer token", "stub": True})
            return ok

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/health":
                with state.lock:
                    state.counts["health"] += 1
                self._send_json(200, {"status": "ok", "stub": True})
                return
            if path == "/capacity":
                if not self._check_auth():
                    return
                with state.lock:
                    state.prune_locked()
                    state.counts["capacity"] += 1
                    active_cnt = len(state.active_sessions)
                    mids = list(state.active_sessions.keys())
                self._send_json(
                    200,
                    {
                        "active": active_cnt,
                        "max": state.max_capacity,
                        "available": max(0, state.max_capacity - active_cnt),
                        "meetingIds": mids,
                        "auth": {
                            "google": {"status": "ok"},
                            "zoom": {"status": "ok"},
                        },
                        "stub": True,
                    },
                )
                return
            if path == "/stub-stats":
                with state.lock:
                    state.prune_locked()
                    snap = dict(state.counts)
                    active_cnt = len(state.active_sessions)
                    mids = list(state.active_sessions.keys())
                    peak = state.peak_active
                    over = state.over_assignments
                    hist = list(state.join_history)
                self._send_json(200, {
                    "stub": True,
                    "max_capacity": state.max_capacity,
                    "session_seconds": state.session_seconds,
                    "active": active_cnt,
                    "meetingIds": mids,
                    "peak_active": peak,
                    "over_assignments": over,
                    "counts": snap,
                    "join_history": hist,
                })
                return
            self._send_json(404, {"error": "Not found", "stub": True})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            body = self._read_json()
            if not self._check_auth(body):
                return
            if path in ("/google/join", "/zoom/join"):
                mid = str(body.get("meetingId") or "")
                with state.lock:
                    state.prune_locked()
                    if state.session_seconds > 0:
                        if mid in state.active_sessions or len(state.active_sessions) >= state.max_capacity:
                            state.counts["join_409"] += 1
                            if len(state.active_sessions) > state.max_capacity:
                                state.over_assignments += 1
                            self._send_json(409, {"error": "Bot is currently busy with another meeting", "stub": True})
                            return
                        state.active_sessions[mid] = time.monotonic() + state.session_seconds
                        if len(state.active_sessions) > state.peak_active:
                            state.peak_active = len(state.active_sessions)
                    state.counts["join"] += 1
                    state.join_history.append({
                        "ts": time.time(),
                        "meetingId": mid,
                        "active_after_join": len(state.active_sessions),
                    })
                self._send_json(
                    202,
                    {"status": "accepted", "meetingId": mid, "stub": True},
                )
                return
            if path == "/stop":
                mid = str(body.get("meetingId") or "")
                with state.lock:
                    state.prune_locked()
                    state.counts["stop"] += 1
                    state.active_sessions.pop(mid, None)
                self._send_json(
                    200,
                    {"status": "stopping", "meetingId": mid, "stub": True},
                )
                return
            self._send_json(404, {"error": "Not found", "stub": True})

    return RecorderStubHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="STUB recorder HTTP server for Phase 2.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=13000)
    parser.add_argument("--max-capacity", type=int, default=1000)
    parser.add_argument("--session-seconds", type=float, default=0.0)
    args = parser.parse_args()

    state = _StubState(
        bearer_token=_load_expected_bearer(),
        max_capacity=args.max_capacity,
        session_seconds=args.session_seconds,
    )
    server = ThreadingHTTPServer((args.host, args.port), _make_handler(state))
    print(f"[STUB] Recorder stub listening on http://{args.host}:{args.port} (no browser/recording/webhook)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
