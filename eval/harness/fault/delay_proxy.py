"""TCP delay proxy STUB for Phase 3 R-21 (slow DB dependency).

Relays TCP bytes between 0.0.0.0:listen_port and target_host:target_port,
injecting configurable artificial RTT latency on client->upstream packets.
Label: STUB (never for production).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class ProxyState:
    def __init__(self, delay_ms: float = 0.0) -> None:
        self.delay_ms = delay_ms
        self.connections_total = 0
        self.delayed_packets = 0


STATE = ProxyState()


class ControlHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, code: int, obj: Any) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/stub-stats":
            self._send(200, {
                "delay_ms": STATE.delay_ms,
                "connections_total": STATE.connections_total,
                "delayed_packets": STATE.delayed_packets,
            })
            return
        self._send(200, {"status": "ok", "stub": "delay_proxy"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path == "/stub-config":
            if "delay_ms" in body:
                STATE.delay_ms = float(body["delay_ms"])
            if body.get("reset"):
                STATE.connections_total = 0
                STATE.delayed_packets = 0
            self._send(200, {"delay_ms": STATE.delay_ms})
            return
        self._send(404, {"error": "not found"})


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, inject_delay: bool) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            if inject_delay and STATE.delay_ms > 0:
                STATE.delayed_packets += 1
                await asyncio.sleep(STATE.delay_ms / 1000.0)
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _handle_conn(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    target_host: str,
    target_port: int,
) -> None:
    STATE.connections_total += 1
    try:
        up_r, up_w = await asyncio.open_connection(target_host, target_port)
    except Exception:
        client_w.close()
        return
    await asyncio.gather(
        _pipe(client_r, up_w, inject_delay=True),
        _pipe(up_r, client_w, inject_delay=False),
        return_exceptions=True,
    )


async def _run_proxy(listen_port: int, target_host: str, target_port: int) -> None:
    srv = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, target_host, target_port),
        "0.0.0.0",
        listen_port,
    )
    print(f"[delay_proxy] TCP 0.0.0.0:{listen_port} -> {target_host}:{target_port}", flush=True)
    async with srv:
        await srv.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run local STUB TCP delay proxy.")
    parser.add_argument("--listen-port", type=int, default=13004)
    parser.add_argument("--control-port", type=int, default=13005)
    parser.add_argument("--target-host", required=True)
    parser.add_argument("--target-port", type=int, required=True)
    parser.add_argument("--delay-ms", type=float, default=0.0)
    args = parser.parse_args()

    STATE.delay_ms = args.delay_ms
    ctrl = ThreadingHTTPServer(("0.0.0.0", args.control_port), ControlHandler)
    t = threading.Thread(target=ctrl.serve_forever, daemon=True)
    t.start()
    try:
        asyncio.run(_run_proxy(args.listen_port, args.target_host, args.target_port))
    except KeyboardInterrupt:
        pass
    finally:
        ctrl.shutdown()
        ctrl.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
