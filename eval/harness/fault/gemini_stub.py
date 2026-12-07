"""STUB: Local Gemini API HTTP server for Phase 3 queue/idempotency/recovery tests.

Supports google-genai File API uploads, files.get, files.delete, generateContent,
embedContent, and batchEmbedContents without making any external AI provider calls.
"""
from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class _StubState:
    def __init__(self, delay_seconds: float = 0.0, port: int = 13001) -> None:
        self.delay_seconds = delay_seconds
        self.port = port
        self.generate_status = 200
        self.stream_status = 200
        self.embed_status = 200
        self.lock = threading.Lock()
        self.counts = {
            "upload_start": 0,
            "upload_finalize": 0,
            "files_get": 0,
            "files_delete": 0,
            "generate_content": 0,
            "embed_content": 0,
            "other": 0,
        }
        self.events: list[dict[str, Any]] = []
        self.inflight_event = threading.Event()

    def record(self, kind: str, path: str) -> None:
        with self.lock:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.events.append({"ts": time.time(), "kind": kind, "path": path})


def _make_handler(state: _StubState):
    class GeminiStubHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> bytes:
            n = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(n) if n > 0 else b""

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/stub-stats":
                with state.lock:
                    snap = {
                        "stub": True,
                        "delay_seconds": state.delay_seconds,
                        "counts": dict(state.counts),
                        "inflight_seen": state.inflight_event.is_set(),
                        "events": list(state.events[-50:]),
                    }
                self._send_json(200, snap)
                return
            if "/files/" in path:
                state.record("files_get", path)
                fname = path.split("/v1beta/", 1)[-1]
                self._send_json(200, {
                    "name": fname,
                    "uri": f"http://host.docker.internal:{state.port}/v1beta/{fname}",
                    "mimeType": "audio/mp4",
                    "state": "ACTIVE",
                })
                return
            state.record("other", path)
            self._send_json(404, {"error": {"code": 404, "message": "not found"}})

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0]
            state.record("files_delete", path)
            self._send_json(200, {})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            raw = self._read_body()

            if path == "/stub-config":
                cfg = json.loads(raw.decode("utf-8") or "{}")
                if "delay_seconds" in cfg:
                    state.delay_seconds = float(cfg["delay_seconds"])
                if "generate_status" in cfg:
                    state.generate_status = int(cfg["generate_status"])
                if "stream_status" in cfg:
                    state.stream_status = int(cfg["stream_status"])
                if "embed_status" in cfg:
                    state.embed_status = int(cfg["embed_status"])
                if cfg.get("reset"):
                    with state.lock:
                        for k in state.counts:
                            state.counts[k] = 0
                        state.events.clear()
                    state.inflight_event.clear()
                self._send_json(200, {
                    "ok": True,
                    "delay_seconds": state.delay_seconds,
                    "generate_status": state.generate_status,
                    "stream_status": state.stream_status,
                    "embed_status": state.embed_status,
                })
                return

            if path.startswith("/upload/"):
                cmd = (self.headers.get("X-Goog-Upload-Command") or "").lower()
                if "start" in cmd:
                    state.record("upload_start", path)
                    uid = uuid.uuid4().hex[:12]
                    host_hdr = self.headers.get("Host") or f"host.docker.internal:{state.port}"
                    up_url = f"http://{host_hdr}/upload/v1beta/files?upload_id={uid}"
                    self._send_json(
                        200,
                        {},
                        extra_headers={
                            "X-Goog-Upload-URL": up_url,
                            "X-Goog-Upload-Status": "active",
                        },
                    )
                    return
                state.record("upload_finalize", path)
                fid = f"files/stub-{uuid.uuid4().hex[:8]}"
                host_hdr = self.headers.get("Host") or f"host.docker.internal:{state.port}"
                self._send_json(
                    200,
                    {
                        "file": {
                            "name": fid,
                            "uri": f"http://{host_hdr}/v1beta/{fid}",
                            "mimeType": "audio/mp4",
                            "state": "ACTIVE",
                        }
                    },
                    extra_headers={"X-Goog-Upload-Status": "final"},
                )
                return

            if ":streamGenerateContent" in path:
                state.record("generate_content", path)
                state.inflight_event.set()
                if state.delay_seconds > 0:
                    time.sleep(state.delay_seconds)
                if state.stream_status != 200:
                    self._send_json(state.stream_status, {
                        "error": {"code": state.stream_status, "message": f"STUB injected stream HTTP {state.stream_status}", "status": "UNAVAILABLE"}
                    })
                    return
                self._send_json(200, [{"candidates": [{"content": {"role": "model", "parts": [{"text": "STUB stream ok"}]}, "finishReason": "STOP"}]}])
                return

            if ":generateContent" in path:
                state.record("generate_content", path)
                state.inflight_event.set()
                if state.delay_seconds > 0:
                    time.sleep(state.delay_seconds)
                if state.generate_status != 200:
                    self._send_json(state.generate_status, {
                        "error": {"code": state.generate_status, "message": f"STUB injected HTTP {state.generate_status}", "status": "UNAVAILABLE"}
                    })
                    return
                transcript_obj = {
                    "title": "EVAL_STUB_Transcription_Meeting",
                    "summary": "Synthetic local STUB transcription used for Phase 3 reliability verification.",
                    "key_points": ["Verified durable queue and idempotent webhook delivery."],
                    "action_items": [],
                    "conclusion": "Completed via local STUB.",
                    "conversation": [
                        {
                            "text": "Speaker 1 - Synthetic audio check for Phase 3.",
                            "timestamp_start": "00:00",
                            "timestamp_end": "00:02",
                        }
                    ],
                }
                self._send_json(200, {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [{"text": json.dumps(transcript_obj)}],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 12,
                        "candidatesTokenCount": 24,
                        "totalTokenCount": 36,
                    },
                })
                return

            if ":batchEmbedContents" in path:
                state.record("embed_content", path)
                if state.embed_status != 200:
                    self._send_json(state.embed_status, {
                        "error": {"code": state.embed_status, "message": f"STUB injected embed HTTP {state.embed_status}", "status": "UNAVAILABLE"}
                    })
                    return
                body_obj = json.loads(raw.decode("utf-8") or "{}")
                reqs = body_obj.get("requests") or [{}]
                vec = [0.05] + [0.0] * 767
                self._send_json(200, {"embeddings": [{"values": vec} for _ in reqs]})
                return

            if ":embedContent" in path:
                state.record("embed_content", path)
                if state.embed_status != 200:
                    self._send_json(state.embed_status, {
                        "error": {"code": state.embed_status, "message": f"STUB injected embed HTTP {state.embed_status}", "status": "UNAVAILABLE"}
                    })
                    return
                vec = [0.05] + [0.0] * 767
                self._send_json(200, {"embedding": {"values": vec}})
                return

            state.record("other", path)
            self._send_json(404, {"error": {"code": 404, "message": f"Unhandled STUB path: {path}"}})

    return GeminiStubHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="STUB Gemini API server for Phase 3.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=13001)
    parser.add_argument("--delay", type=float, default=0.0)
    args = parser.parse_args()

    state = _StubState(delay_seconds=args.delay, port=args.port)
    srv = ThreadingHTTPServer((args.host, args.port), _make_handler(state))
    print(f"[STUB] Gemini API stub listening on http://{args.host}:{args.port} (delay={args.delay}s)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
