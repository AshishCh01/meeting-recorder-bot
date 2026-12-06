"""Background 1 Hz telemetry collector for Phase 2 load runs.

Samples simultaneously:
  - Host CPU % and memory usage (psutil)
  - k6 generator process CPU % and RSS MB (if running)
  - Backend DB pool metrics from GET /debug/db-pool
  - Per-container CPU % and MemUsage/Mem% via `docker stats --no-stream`
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import psutil


def _parse_mem_mb(raw: str) -> Optional[float]:
    raw = (raw or "").strip()
    if not raw:
        return None
    # e.g. "123.4MiB / 7.65GiB" -> take first token
    first = raw.split("/")[0].strip()
    num_str = ""
    unit = ""
    for ch in first:
        if ch.isdigit() or ch == ".":
            num_str += ch
        else:
            unit += ch
    if not num_str:
        return None
    val = float(num_str)
    u = unit.strip().lower()
    if u.startswith("g"):
        return round(val * 1024.0, 2)
    if u.startswith("m"):
        return round(val, 2)
    if u.startswith("k"):
        return round(val / 1024.0, 3)
    if u.startswith("b"):
        return round(val / (1024.0 * 1024.0), 4)
    return None


def _parse_pct(raw: str) -> Optional[float]:
    raw = (raw or "").strip().rstrip("%")
    try:
        return round(float(raw), 3)
    except ValueError:
        return None


class TelemetryCollector:
    """Thread-safe 1 Hz host/docker/pool collector writing JSONL."""

    def __init__(
        self,
        *,
        out_path: Path,
        base_url: str = "http://127.0.0.1:8000",
        interval_seconds: float = 1.0,
        step_label: str = "",
    ) -> None:
        self.out_path = out_path
        self.base_url = base_url.rstrip("/")
        self.interval_seconds = interval_seconds
        self.step_label = step_label
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._latest_docker: dict[str, Any] = {}
        self._threads: list[threading.Thread] = []

    def set_step(self, label: str) -> None:
        with self._lock:
            self.step_label = label

    def _docker_loop(self) -> None:
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                proc = subprocess.run(
                    ["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    parsed: dict[str, Any] = {}
                    for line in proc.stdout.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        obj = json.loads(line)
                        name = obj.get("Name") or obj.get("Container")
                        if not name:
                            continue
                        parsed[name] = {
                            "cpu_pct": _parse_pct(obj.get("CPUPerc", "")),
                            "mem_mb": _parse_mem_mb(obj.get("MemUsage", "")),
                            "mem_pct": _parse_pct(obj.get("MemPerc", "")),
                        }
                    with self._lock:
                        self._latest_docker = parsed
            except Exception:
                pass
            elapsed = time.monotonic() - t0
            wait_s = max(0.1, self.interval_seconds - elapsed)
            self._stop_event.wait(wait_s)

    def _poll_loop(self) -> None:
        # Prime psutil CPU baseline
        psutil.cpu_percent(interval=None)
        k6_procs: dict[int, psutil.Process] = {}
        self.out_path.parent.mkdir(parents=True, exist_ok=True)

        with (
            httpx.Client(trust_env=False, timeout=2.0) as client,
            self.out_path.open("a", encoding="utf-8") as fh,
        ):
            while not self._stop_event.is_set():
                t0 = time.monotonic()
                now_iso = datetime.now(timezone.utc).isoformat()
                host_cpu = psutil.cpu_percent(interval=None)
                vm = psutil.virtual_memory()

                # k6 process CPU/RSS (normalized across logical cores to match host % scale and raw process %)
                k6_cpu_raw = 0.0
                k6_rss_mb = 0.0
                k6_count = 0
                alive_pids = set()
                for proc in psutil.process_iter(["pid", "name"]):
                    try:
                        pname = (proc.info.get("name") or "").lower()
                        if "k6" in pname:
                            pid = proc.info["pid"]
                            alive_pids.add(pid)
                            p = k6_procs.get(pid)
                            if p is None:
                                p = psutil.Process(pid)
                                p.cpu_percent(interval=None)
                                k6_procs[pid] = p
                            else:
                                k6_cpu_raw += p.cpu_percent(interval=None)
                            k6_rss_mb += p.memory_info().rss / (1024 * 1024)
                            k6_count += 1
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                for dead in set(k6_procs) - alive_pids:
                    del k6_procs[dead]

                logical_cpus = psutil.cpu_count(logical=True) or 1
                k6_cpu_host_pct = round(k6_cpu_raw / logical_cpus, 3)

                pool_data: Optional[dict[str, Any]] = None
                pool_err: Optional[str] = None
                try:
                    resp = client.get(f"{self.base_url}/debug/db-pool")
                    if resp.status_code == 200:
                        pool_data = resp.json()
                    else:
                        pool_err = f"HTTP {resp.status_code}"
                except Exception as exc:
                    pool_err = type(exc).__name__

                with self._lock:
                    step = self.step_label
                    docker_snap = dict(self._latest_docker)

                record = {
                    "ts_utc": now_iso,
                    "ts_epoch": round(time.time(), 3),
                    "step": step,
                    "host": {
                        "cpu_pct": round(float(host_cpu), 2),
                        "ram_used_mb": round(vm.used / (1024 * 1024), 1),
                        "ram_pct": round(float(vm.percent), 2),
                    },
                    "k6": {
                        "processes": k6_count,
                        "cpu_host_pct": k6_cpu_host_pct,
                        "cpu_raw_pct": round(k6_cpu_raw, 2),
                        "rss_mb": round(k6_rss_mb, 2),
                    },
                    "db_pool": pool_data,
                    "db_pool_error": pool_err,
                    "docker": docker_snap,
                }
                fh.write(json.dumps(record) + "\n")
                fh.flush()

                elapsed = time.monotonic() - t0
                self._stop_event.wait(max(0.05, self.interval_seconds - elapsed))

    def start(self) -> None:
        self._stop_event.clear()
        t_doc = threading.Thread(target=self._docker_loop, daemon=True)
        t_poll = threading.Thread(target=self._poll_loop, daemon=True)
        self._threads = [t_doc, t_poll]
        t_doc.start()
        t_poll.start()

    def stop(self) -> None:
        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=6.0)
        self._threads.clear()
