"""Phase 0 baseline measurements (0-01 through 0-05).

Every metric writes raw CSV/JSONL/JSON samples to the Phase 0 run folder.
Uses numpy.percentile (linear interpolation) consistently across all metrics.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
AUDIO_EXTS = {".m4a", ".wav", ".mp3", ".ogg", ".webm", ".flac", ".aac", ".mp4", ".y4m"}
EXCLUDE_DIRS = {".git", "node_modules", "venv", "__pycache__", ".pytest_cache", "dist"}


def _read_dotenv_values(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _percentiles(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"min": None, "p50": None, "p95": None, "p99": None, "max": None}
    arr = np.asarray(values, dtype=float)
    return {
        "min": round(float(np.min(arr)), 3),
        "p50": round(float(np.percentile(arr, 50, method="linear")), 3),
        "p95": round(float(np.percentile(arr, 95, method="linear")), 3),
        "p99": round(float(np.percentile(arr, 99, method="linear")), 3),
        "max": round(float(np.max(arr)), 3),
    }


def ensure_loopback_no_proxy() -> None:
    """Ensure localhost/127.0.0.1/::1 bypass proxy env vars (matches set_eval_env.*)."""
    cur = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    parts = [p.strip() for p in cur.split(",") if p.strip()]
    for item in ("127.0.0.1", "localhost", "::1"):
        if item not in parts:
            parts.append(item)
    merged = ",".join(parts)
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged


def run_0_01(out_dir: Path, n: int = 100, *, trust_env: bool = True, file_stem: str = "0-01_network_rtt") -> dict[str, Any]:
    """100 timed HTTPS requests to Supabase host and each AI provider API host."""
    env_vals = _read_dotenv_values(BACKEND_DIR / ".env")
    supa_url = env_vals.get("SUPABASE_URL", "").rstrip("/")
    targets = []
    if supa_url:
        targets.append(("supabase", f"{supa_url}/auth/v1/health"))
    else:
        targets.append(("supabase", ""))
    targets.extend(
        [
            ("gemini", "https://generativelanguage.googleapis.com/"),
            ("groq", "https://api.groq.com/"),
            ("jina", "https://api.jina.ai/"),
            ("sarvam", "https://api.sarvam.ai/"),
        ]
    )

    csv_path = out_dir / f"{file_stem}.csv"
    proxy_active = trust_env and bool(os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"))
    summary: dict[str, Any] = {
        "metric_id": "0-01",
        "mode": "measured_through_proxy" if proxy_active else "direct_egress",
        "n_per_host": n,
        "percentile_method": "linear_interpolation (numpy.percentile default)",
        "https_proxy_active": proxy_active,
        "hosts": {},
    }

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["host_label", "host", "url", "seq", "status_code", "latency_ms", "error"])

        for label, url in targets:
            if not url:
                summary["hosts"][label] = {"status": "N/A", "reason": "SUPABASE_URL not configured"}
                continue
            hostname = urlparse(url).hostname or url
            latencies: list[float] = []
            failures = 0
            status_counts: dict[str, int] = {}

            with httpx.Client(timeout=15.0, follow_redirects=False, trust_env=trust_env) as client:
                for seq in range(1, n + 1):
                    t0 = time.perf_counter()
                    try:
                        resp = client.get(url)
                        ms = (time.perf_counter() - t0) * 1000.0
                        code_key = str(resp.status_code)
                        status_counts[code_key] = status_counts.get(code_key, 0) + 1
                        latencies.append(ms)
                        writer.writerow([label, hostname, url, seq, resp.status_code, f"{ms:.3f}", ""])
                    except Exception as exc:
                        ms = (time.perf_counter() - t0) * 1000.0
                        failures += 1
                        err_name = type(exc).__name__
                        status_counts[err_name] = status_counts.get(err_name, 0) + 1
                        writer.writerow([label, hostname, url, seq, "", f"{ms:.3f}", f"{err_name}: {exc}"])

            stats = _percentiles(latencies)
            summary["hosts"][label] = {
                "host": hostname,
                "url": url,
                "n": n,
                "completed_responses": len(latencies),
                "failures": failures,
                "status_counts": status_counts,
                "min_ms": stats["min"],
                "p50_ms": stats["p50"],
                "p95_ms": stats["p95"],
                "max_ms": stats["max"],
            }

    (out_dir / f"{file_stem}_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def _parse_cpu_pct(raw: str) -> float:
    return float(raw.strip().rstrip("%"))


def _parse_mem_mb(raw: str) -> tuple[float, float]:
    # Format e.g. "94.35MiB / 15.32GiB"
    parts = [p.strip() for p in raw.split("/")]
    def _to_mb(token: str) -> float:
        tok = token.strip()
        for suffix, mult in [("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1.0 / 1024.0), ("GB", 1000.0), ("MB", 1.0), ("kB", 0.001), ("B", 1.0 / (1024.0 * 1024.0))]:
            if tok.endswith(suffix):
                return float(tok[: -len(suffix)].strip()) * mult
        return float(tok)
    used = _to_mb(parts[0])
    limit = _to_mb(parts[1]) if len(parts) > 1 else 0.0
    return used, limit


def run_0_02(out_dir: Path, duration_seconds: int = 300) -> dict[str, Any]:
    """Sample docker stats every second for 5 minutes (300s) with no load."""
    csv_path = out_dir / "0-02_docker_stats.csv"
    per_container_cpu: dict[str, list[float]] = {}
    per_container_mem: dict[str, list[float]] = {}
    sample_count = 0
    errors: list[str] = []

    started = time.monotonic()
    deadline = started + duration_seconds

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["timestamp_utc", "sample_idx", "container", "cpu_pct", "mem_used_mb", "mem_limit_mb", "mem_pct"])

        while True:
            tick_start = time.monotonic()
            if tick_start >= deadline and sample_count > 0:
                break
            sample_count += 1
            ts = datetime.now(timezone.utc).isoformat()
            proc = subprocess.run(
                [
                    "docker",
                    "stats",
                    "--no-stream",
                    "--format",
                    "{{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.MemPerc}}",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                errors.append(f"sample {sample_count}: {proc.stderr.strip()}")
            else:
                for line in proc.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    cols = [c.strip() for c in line.split(",")]
                    if len(cols) != 4:
                        continue
                    name, cpu_raw, mem_raw, mem_pct_raw = cols
                    if not name.startswith("meeting-recorder-bot-"):
                        continue
                    try:
                        cpu = _parse_cpu_pct(cpu_raw)
                        mem_mb, mem_limit_mb = _parse_mem_mb(mem_raw)
                        mem_pct = _parse_cpu_pct(mem_pct_raw)
                    except ValueError:
                        continue
                    per_container_cpu.setdefault(name, []).append(cpu)
                    per_container_mem.setdefault(name, []).append(mem_mb)
                    writer.writerow([ts, sample_count, name, f"{cpu:.2f}", f"{mem_mb:.3f}", f"{mem_limit_mb:.3f}", f"{mem_pct:.2f}"])

            if time.monotonic() >= deadline:
                break
            sleep_for = max(0.0, 1.0 - (time.monotonic() - tick_start))
            if sleep_for > 0:
                time.sleep(sleep_for)

    elapsed = round(time.monotonic() - started, 2)
    containers_summary: dict[str, Any] = {}
    for name in sorted(per_container_cpu):
        cpus = np.asarray(per_container_cpu[name], dtype=float)
        mems = np.asarray(per_container_mem[name], dtype=float)
        containers_summary[name] = {
            "samples": int(len(cpus)),
            "cpu_mean_pct": round(float(np.mean(cpus)), 3),
            "cpu_peak_pct": round(float(np.max(cpus)), 3),
            "mem_mean_mb": round(float(np.mean(mems)), 2),
            "mem_peak_mb": round(float(np.max(mems)), 2),
        }

    summary = {
        "metric_id": "0-02",
        "target_duration_seconds": duration_seconds,
        "actual_duration_seconds": elapsed,
        "sample_rounds": sample_count,
        "errors": errors,
        "containers": containers_summary,
        "note": "docker stats reports working-set/MemUsage on Windows Docker Desktop Linux VM (not Linux cgroup anon RSS verbatim).",
    }
    (out_dir / "0-02_docker_stats_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def run_0_03(out_dir: Path, warmups: int = 15, n: int = 200) -> dict[str, Any]:
    """200 serial GET /health requests after 15 warm-ups."""
    base_url = os.environ.get("EVAL_BASE_URL", "http://localhost:8000").rstrip("/")
    url = f"{base_url}/health"
    csv_path = out_dir / "0-03_health_latency.csv"
    latencies: list[float] = []
    errors = 0
    status_counts: dict[str, int] = {}

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["seq", "is_warmup", "status_code", "latency_ms", "error"])
        with httpx.Client(trust_env=False, timeout=10.0) as client:
            for idx in range(1, warmups + n + 1):
                is_warmup = idx <= warmups
                t0 = time.perf_counter()
                try:
                    resp = client.get(url)
                    ms = (time.perf_counter() - t0) * 1000.0
                    writer.writerow([idx, str(is_warmup).lower(), resp.status_code, f"{ms:.3f}", ""])
                    if not is_warmup:
                        code_key = str(resp.status_code)
                        status_counts[code_key] = status_counts.get(code_key, 0) + 1
                        if 200 <= resp.status_code < 300:
                            latencies.append(ms)
                        else:
                            errors += 1
                except Exception as exc:
                    ms = (time.perf_counter() - t0) * 1000.0
                    err_str = f"{type(exc).__name__}: {exc}"
                    writer.writerow([idx, str(is_warmup).lower(), "", f"{ms:.3f}", err_str])
                    if not is_warmup:
                        errors += 1
                        status_counts[type(exc).__name__] = status_counts.get(type(exc).__name__, 0) + 1

    stats = _percentiles(latencies)
    summary = {
        "metric_id": "0-03",
        "url": url,
        "warmup_requests": warmups,
        "measured_requests": n,
        "successful_responses": len(latencies),
        "errors": errors,
        "status_counts": status_counts,
        "percentile_method": "linear_interpolation (numpy.percentile default)",
        "min_ms": stats["min"],
        "p50_ms": stats["p50"],
        "p95_ms": stats["p95"],
        "p99_ms": stats["p99"],
        "max_ms": stats["max"],
    }
    (out_dir / "0-03_health_latency_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def run_0_04(out_dir: Path) -> dict[str, Any]:
    """Collect programmatically observable provider quota/rate-limit facts and headers."""
    values = _read_dotenv_values(BACKEND_DIR / ".env")
    manual_msg = "must be checked manually in the provider dashboard"

    def _extract_headers(headers: httpx.Headers) -> dict[str, str]:
        return {
            k: v
            for k, v in headers.items()
            if any(tok in k.lower() for tok in ("ratelimit", "rate-limit", "retry-after", "quota", "limit", "remaining"))
        }

    providers: dict[str, Any] = {}
    with httpx.Client(timeout=15.0) as client:
        # Gemini: list 1 model (no generation cost)
        if values.get("GEMINI_API_KEY"):
            r = client.get(
                "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                headers={"x-goog-api-key": values["GEMINI_API_KEY"]},
            )
            providers["gemini"] = {
                "probe": "GET /v1beta/models?pageSize=1",
                "http_status": r.status_code,
                "rate_limit_headers": _extract_headers(r.headers),
                "tier_and_quotas": manual_msg,
                "spend_cap": manual_msg,
            }
        else:
            providers["gemini"] = {"status": "N/A", "reason": "GEMINI_API_KEY missing"}

        # Groq: GET /models AND 1 minimal 1-token chat completion? No, avoid paid generation unless needed; check GET /models first
        if values.get("GROQ_API_KEY"):
            r = client.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {values['GROQ_API_KEY']}"},
            )
            models_count = len((r.json() or {}).get("data", [])) if r.status_code == 200 else None
            providers["groq"] = {
                "probe": "GET /openai/v1/models",
                "http_status": r.status_code,
                "models_visible": models_count,
                "rate_limit_headers": _extract_headers(r.headers),
                "note": "Groq /openai/v1/models returns 0 rate-limit headers; x-ratelimit-* headers are emitted only on POST /chat/completions.",
                "tier_and_quotas": manual_msg,
                "spend_cap": manual_msg,
            }
        else:
            providers["groq"] = {"status": "N/A", "reason": "GROQ_API_KEY missing"}

        if values.get("JINA_API_KEY"):
            r = client.get(
                "https://api.jina.ai/v1/models",
                headers={"Authorization": f"Bearer {values['JINA_API_KEY']}"},
            )
            providers["jina"] = {
                "probe": "GET /v1/models",
                "http_status": r.status_code,
                "rate_limit_headers": _extract_headers(r.headers),
                "tier_and_quotas": manual_msg,
                "spend_cap": manual_msg,
            }
        else:
            providers["jina"] = {"status": "N/A", "reason": "JINA_API_KEY missing"}

        if values.get("SARVAM_API_KEY"):
            r = client.get(
                "https://api.sarvam.ai/v1/models",
                headers={"api-subscription-key": values["SARVAM_API_KEY"]},
            )
            providers["sarvam"] = {
                "probe": "GET /v1/models",
                "http_status": r.status_code,
                "rate_limit_headers": _extract_headers(r.headers),
                "tier_and_quotas": manual_msg,
                "spend_cap": manual_msg,
            }
        else:
            providers["sarvam"] = {"status": "N/A", "reason": "SARVAM_API_KEY missing"}

    payload = {
        "metric_id": "0-04",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "providers": providers,
    }
    (out_dir / "0-04_provider_quotas.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_0_05(out_dir: Path) -> dict[str, Any]:
    """Compute SHA-256 of every file in eval/data and every audio file in the repo."""
    targets: set[Path] = set()
    eval_data_dir = ROOT / "eval" / "data"
    if eval_data_dir.exists():
        for p in eval_data_dir.rglob("*"):
            if p.is_file() and p.name != "datasets.lock":
                targets.add(p)

    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        for fname in filenames:
            p = Path(dirpath) / fname
            if p.suffix.lower() in AUDIO_EXTS:
                targets.add(p)

    entries = []
    for p in sorted(targets, key=lambda x: str(x.relative_to(ROOT)).replace("\\", "/")):
        rel = str(p.relative_to(ROOT)).replace("\\", "/")
        entries.append(
            {
                "path": rel,
                "bytes": p.stat().st_size,
                "sha256": _sha256_file(p),
            }
        )

    lock_payload = {
        "metric_id": "0-05",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "file_count": len(entries),
        "files": entries,
    }
    lock_path = eval_data_dir / "datasets.lock"
    lock_path.write_text(json.dumps(lock_payload, indent=2) + "\n", encoding="utf-8")
    (out_dir / "0-05_datasets_lock.json").write_text(
        json.dumps(lock_payload, indent=2) + "\n", encoding="utf-8"
    )
    return lock_payload


def main() -> int:
    ensure_loopback_no_proxy()
    parser = argparse.ArgumentParser(description="Run Phase 0 baseline measurements 0-01 to 0-05.")
    parser.add_argument("--out-dir", required=True, help="Run directory under eval/runs/")
    parser.add_argument("--stats-seconds", type=int, default=300, help="Duration for 0-02 docker stats")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print("Running 0-05 (dataset & audio SHA-256)...")
    run_0_05(out_dir)
    print("Running 0-04 (provider quota/header checks)...")
    run_0_04(out_dir)
    print("Running 0-01 (100 HTTPS RTT pings per host)...")
    run_0_01(out_dir, n=100)
    print("Running 0-03 (15 warmups + 200 GET /health)...")
    run_0_03(out_dir, warmups=15, n=200)
    print(f"Running 0-02 (docker stats every 1s for {args.stats_seconds}s)...")
    run_0_02(out_dir, duration_seconds=args.stats_seconds)
    print("All Phase 0 baseline measurements complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
