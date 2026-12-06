"""Local STUB JWKS HTTP server for Phase 3 R-14 tests.

Serves ES256 public keys at /.well-known/jwks.json with controllable rotation
and outage modes, plus /mint-test-token for harness-only synthetic tokens.
Label: STUB (never for production).
"""
from __future__ import annotations

import argparse
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import ec


def _b64u_int(val: int, length: int = 32) -> str:
    return base64.urlsafe_b64encode(val.to_bytes(length, "big")).rstrip(b"=").decode("ascii")


def _make_es256_key(kid: str) -> dict[str, Any]:
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "alg": "ES256",
        "use": "sig",
        "kid": kid,
        "x": _b64u_int(nums.x, 32),
        "y": _b64u_int(nums.y, 32),
    }
    return {"kid": kid, "private": priv, "jwk": jwk}


class StubState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.keys = {
            "eval-kid-1": _make_es256_key("eval-kid-1"),
            "eval-kid-2": _make_es256_key("eval-kid-2"),
        }
        self.mode = "initial"  # initial (kid-1 only) | rotated (kid-1 + kid-2) | down (HTTP 500)
        self.jwks_fetch_count = 0
        self.fetch_timestamps: list[float] = []
        self.fetch_modes: list[str] = []


STATE = StubState()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, body: Any) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        if self.path.startswith("/.well-known/jwks.json"):
            with STATE.lock:
                STATE.jwks_fetch_count += 1
                STATE.fetch_timestamps.append(round(time.time(), 3))
                STATE.fetch_modes.append(STATE.mode)
                mode = STATE.mode
                if mode == "down":
                    self._send_json(500, {"error": "STUB JWKS outage"})
                    return
                if mode == "rotated":
                    keys = [STATE.keys["eval-kid-1"]["jwk"], STATE.keys["eval-kid-2"]["jwk"]]
                else:
                    keys = [STATE.keys["eval-kid-1"]["jwk"]]
            self._send_json(200, {"keys": keys})
            return

        if self.path == "/stub-stats":
            with STATE.lock:
                self._send_json(200, {
                    "mode": STATE.mode,
                    "jwks_fetch_count": STATE.jwks_fetch_count,
                    "fetch_timestamps": list(STATE.fetch_timestamps),
                    "fetch_modes": list(STATE.fetch_modes),
                })
            return

        if self.path == "/health":
            self._send_json(200, {"status": "ok", "stub": "jwks"})
            return

        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        body = self._read_json()
        if self.path == "/stub-config":
            with STATE.lock:
                if body.get("reset"):
                    STATE.jwks_fetch_count = 0
                    STATE.fetch_timestamps.clear()
                    STATE.fetch_modes.clear()
                if "mode" in body:
                    STATE.mode = str(body["mode"])
            self._send_json(200, {"status": "configured", "mode": STATE.mode})
            return

        if self.path == "/mint-test-token":
            kid = str(body.get("kid") or "eval-kid-1")
            key_entry = STATE.keys.get(kid) or STATE.keys["eval-kid-1"]
            now = int(time.time())
            payload = {
                "sub": str(body["sub"]),
                "aud": str(body.get("aud") or "authenticated"),
                "iss": str(body.get("iss") or ""),
                "iat": now - 10,
                "exp": now + int(body.get("exp_offset") or 600),
                "role": "authenticated",
            }
            tok = jwt.encode(payload, key_entry["private"], algorithm="ES256", headers={"kid": kid})
            self._send_json(200, {"token": tok, "kid": kid})
            return

        self._send_json(404, {"error": "not found"})


def main() -> int:
    parser = argparse.ArgumentParser(description="Run local STUB JWKS server.")
    parser.add_argument("--port", type=int, default=13003)
    args = parser.parse_args()
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    print(f"[jwks_stub] listening on 0.0.0.0:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
