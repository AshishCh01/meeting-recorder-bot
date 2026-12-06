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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]


def _load_expected_bearer() -> str:
    env_tok = os.environ.get("MEETING_BOT_BEARER_TOKEN") or os.environ.get("BEARER_TOKEN")
    if env_tok:
        return env_tok
    backend_env = ROOT / "backend" / ".env"
    if backend_env.exists():
        for raw in backend_env.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and line.startswith("MEETING_BOT_BEARER_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


class _StubState:
    def __init__(self, bearer_token: str, max_capacity: int = 1000) -> None:
        self.bearer_token = bearer_token
        self.max_capacity = max_capacity
        self.lock = threading.Lock()
        self.counts = {"health": 0, "capacity": 0, "join": 0, "stop": 0, "unauthorized": 0}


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
                    state.counts["capacity"] += 1
                self._send_json(
                    200,
                    {
                        "active": 0,
                        "max": state.max_capacity,
                        "available": state.max_capacity,
                        "meetingIds": [],
                        "auth": {
                            "google": {"status": "healthy"},
                            "zoom": {"status": "healthy"},
                        },
                        "stub": True,
                    },
                )
                return
            if path == "/stub-stats":
                with state.lock:
                    snap = dict(state.counts)
                self._send_json(200, {"stub": True, "counts": snap})
                return
            self._send_json(404, {"error": "Not found", "stub": True})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            body = self._read_json()
            if not self._check_auth(body):
                return
            if path in ("/google/join", "/zoom/join"):
                with state.lock:
                    state.counts["join"] += 1
                self._send_json(
                    202,
                    {"status": "accepted", "meetingId": body.get("meetingId"), "stub": True},
                )
                return
            if path == "/stop":
                with state.lock:
                    state.counts["stop"] += 1
                self._send_json(
                    200,
                    {"status": "stopping", "meetingId": body.get("meetingId"), "stub": True},
                )
                return
            self._send_json(404, {"error": "Not found", "stub": True})

    return RecorderStubHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="STUB recorder HTTP server for Phase 2.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=13000)
    args = parser.parse_args()

    state = _StubState(bearer_token=_load_expected_bearer())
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
