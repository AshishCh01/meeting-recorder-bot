"""Statistical, k6 CSV, and telemetry summarization helpers for Phase 2."""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any, Optional

import numpy as np

BOOTSTRAP_SEED = 20261206
BOOTSTRAP_RESAMPLES = 10_000


def linear_percentiles(values: list[float]) -> dict[str, Optional[float]]:
    if not values:
        return {"n": 0, "min": None, "p50": None, "p95": None, "p99": None, "max": None, "mean": None}
    arr = np.asarray(values, dtype=float)
    return {
        "n": int(arr.size),
        "min": round(float(np.min(arr)), 3),
        "p50": round(float(np.percentile(arr, 50, method="linear")), 3),
        "p95": round(float(np.percentile(arr, 95, method="linear")), 3),
        "p99": round(float(np.percentile(arr, 99, method="linear")), 3),
        "max": round(float(np.max(arr)), 3),
        "mean": round(float(np.mean(arr)), 3),
    }


def bootstrap_median_ci(
    values: list[float],
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Optional[float]]:
    if not values:
        return {"median": None, "ci95_low": None, "ci95_high": None}
    arr = np.asarray(values, dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, arr.size, size=(resamples, arr.size))
    medians = np.median(arr[idx], axis=1)
    lo, hi = np.percentile(medians, [2.5, 97.5], method="linear")
    return {
        "median": round(float(np.median(arr)), 3),
        "ci95_low": round(float(lo), 3),
        "ci95_high": round(float(hi), 3),
    }


def bootstrap_pct_change_ci(
    baseline_values: list[float],
    treatment_values: list[float],
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Optional[float]]:
    """Bootstrap 95% CI for percent change (treatment - baseline) / baseline * 100 of medians."""
    if not baseline_values or not treatment_values:
        return {"pct_change": None, "ci95_low": None, "ci95_high": None, "abs_diff_ms": None}
    a = np.asarray(baseline_values, dtype=float)
    b = np.asarray(treatment_values, dtype=float)
    base_med = float(np.median(a))
    treat_med = float(np.median(b))
    rng = np.random.default_rng(seed)
    ia = rng.integers(0, a.size, size=(resamples, a.size))
    ib = rng.integers(0, b.size, size=(resamples, b.size))
    ma = np.median(a[ia], axis=1)
    mb = np.median(b[ib], axis=1)
    pct = ((mb - ma) / ma) * 100.0
    diff = mb - ma
    p_lo, p_hi = np.percentile(pct, [2.5, 97.5], method="linear")
    d_lo, d_hi = np.percentile(diff, [2.5, 97.5], method="linear")
    return {
        "baseline_median_ms": round(base_med, 3),
        "treatment_median_ms": round(treat_med, 3),
        "abs_diff_ms": round(treat_med - base_med, 3),
        "abs_diff_ci95_low_ms": round(float(d_lo), 3),
        "abs_diff_ci95_high_ms": round(float(d_hi), 3),
        "pct_change": round(((treat_med - base_med) / base_med) * 100.0, 2),
        "ci95_low_pct": round(float(p_lo), 2),
        "ci95_high_pct": round(float(p_hi), 2),
    }


def wilson_ci(successes: int, total: int, z: float = 1.959963984540054) -> dict[str, Optional[float]]:
    if total <= 0:
        return {"rate": None, "ci95_low": None, "ci95_high": None}
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return {
        "rate": round(p, 6),
        "ci95_low": round(max(0.0, center - half), 6),
        "ci95_high": round(min(1.0, center + half), 6),
    }


def summarize_three_runs(run_summaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Given 3 run summary dicts with p50, p95, p99, compute median-of-medians, min/max, and CV%."""
    p50s = [r["p50"] for r in run_summaries if r.get("p50") is not None]
    p95s = [r["p95"] for r in run_summaries if r.get("p95") is not None]
    p99s = [r["p99"] for r in run_summaries if r.get("p99") is not None]
    if not p50s:
        return {"runs": len(run_summaries), "p50_median": None, "cv_pct": None, "cv_over_10pct": False}

    mean_p50 = float(np.mean(p50s))
    std_p50 = float(np.std(p50s, ddof=1)) if len(p50s) > 1 else 0.0
    cv_pct = round((std_p50 / mean_p50) * 100.0, 2) if mean_p50 > 0 else 0.0
    return {
        "runs": len(run_summaries),
        "p50_median_ms": round(float(np.median(p50s)), 3),
        "p50_min_ms": round(float(np.min(p50s)), 3),
        "p50_max_ms": round(float(np.max(p50s)), 3),
        "p95_median_ms": round(float(np.median(p95s)), 3) if p95s else None,
        "p95_min_ms": round(float(np.min(p95s)), 3) if p95s else None,
        "p95_max_ms": round(float(np.max(p95s)), 3) if p95s else None,
        "p99_median_ms": round(float(np.median(p99s)), 3) if p99s else None,
        "p99_min_ms": round(float(np.min(p99s)), 3) if p99s else None,
        "p99_max_ms": round(float(np.max(p99s)), 3) if p99s else None,
        "p50_cv_pct": cv_pct,
        "cv_over_10pct": cv_pct > 10.0,
    }


def _parse_extra_tags(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not raw:
        return out
    for part in raw.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


def parse_k6_csv(
    csv_path: Path,
    *,
    phase_filter: Optional[str] = "measure",
    ok_statuses: tuple[str, ...] = ("200", "201", "202", "204"),
) -> dict[str, Any]:
    """Parse k6 --out csv output keeping ALL failures/503/429 in denominators."""
    latencies: list[float] = []
    timestamps: list[float] = []
    status_counts: dict[str, int] = {}
    error_counts: dict[str, int] = {}
    dropped_iterations = 0
    iterations_completed = 0
    endpoint_latencies: dict[str, list[float]] = {}
    endpoint_status: dict[str, dict[str, int]] = {}

    with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            mname = row.get("metric_name")
            tags = _parse_extra_tags(row.get("extra_tags") or "")
            scenario = (row.get("scenario") or "").strip()
            phase_val = tags.get("phase") or (scenario if scenario in ("warmup", "measure") else None)
            ep_val = tags.get("endpoint") or row.get("name") or "default"

            if mname == "dropped_iterations":
                if phase_filter and phase_val != phase_filter:
                    continue
                try:
                    dropped_iterations += int(float(row.get("metric_value") or 0))
                except ValueError:
                    dropped_iterations += 1
                continue

            if mname == "iterations":
                if phase_filter and phase_val != phase_filter:
                    continue
                try:
                    iterations_completed += int(float(row.get("metric_value") or 0))
                except ValueError:
                    iterations_completed += 1
                continue

            if mname != "http_req_duration":
                continue
            if phase_filter and phase_val != phase_filter:
                continue

            try:
                dur_ms = float(row["metric_value"])
                ts_s = float(row["timestamp"])
            except (KeyError, ValueError, TypeError):
                continue

            st = (row.get("status") or "0").strip() or "0"
            err = (row.get("error") or "").strip()

            latencies.append(dur_ms)
            timestamps.append(ts_s)
            status_counts[st] = status_counts.get(st, 0) + 1
            if err:
                error_counts[err] = error_counts.get(err, 0) + 1

            endpoint_latencies.setdefault(ep_val, []).append(dur_ms)
            ep_st = endpoint_status.setdefault(ep_val, {})
            ep_st[st] = ep_st.get(st, 0) + 1

    total_reqs = len(latencies)
    ok_count = sum(status_counts.get(s, 0) for s in ok_statuses)
    error_count = total_reqs - ok_count
    err_rate = (error_count / total_reqs) if total_reqs > 0 else 0.0
    duration_s = (max(timestamps) - min(timestamps)) if len(timestamps) >= 2 else 0.0
    achieved_rps = (total_reqs / duration_s) if duration_s > 0 else None

    per_endpoint: dict[str, Any] = {}
    for ep, lats in sorted(endpoint_latencies.items()):
        sts = endpoint_status[ep]
        ep_ok = sum(sts.get(s, 0) for s in ok_statuses)
        ep_total = len(lats)
        per_endpoint[ep] = {
            **linear_percentiles(lats),
            "status_counts": sts,
            "error_rate_pct": round(((ep_total - ep_ok) / ep_total) * 100.0, 3) if ep_total else 0.0,
        }

    return {
        "requests_total": total_reqs,
        "requests_ok": ok_count,
        "requests_failed": error_count,
        "error_rate_pct": round(err_rate * 100.0, 3),
        "error_rate_wilson": wilson_ci(error_count, total_reqs),
        "status_counts": dict(sorted(status_counts.items())),
        "transport_errors": error_counts,
        "dropped_iterations": dropped_iterations,
        "iterations_completed": iterations_completed,
        "measured_span_seconds": round(duration_s, 3),
        "achieved_rps": round(achieved_rps, 3) if achieved_rps is not None else None,
        "latency_ms": linear_percentiles(latencies),
        "per_endpoint": per_endpoint,
    }


def summarize_telemetry(jsonl_path: Path) -> dict[str, dict[str, Any]]:
    """Aggregate 1 Hz telemetry JSONL grouped by step label."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    if not jsonl_path.exists():
        return {}
    for raw in jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        rec = json.loads(raw)
        step = rec.get("step") or "default"
        grouped.setdefault(step, []).append(rec)

    out: dict[str, dict[str, Any]] = {}
    for step, rows in grouped.items():
        host_cpus = [r["host"]["cpu_pct"] for r in rows if r.get("host") and r["host"].get("cpu_pct") is not None]
        k6_cpus = [r["k6"]["cpu_host_pct"] for r in rows if r.get("k6") and r["k6"].get("cpu_host_pct") is not None]
        k6_rss = [r["k6"]["rss_mb"] for r in rows if r.get("k6") and r["k6"].get("rss_mb") is not None]

        pools = [r["db_pool"] for r in rows if r.get("db_pool")]
        in_use = [p["connections_in_use"] for p in pools]
        waiting = [p["waiting"] for p in pools]
        exh = [p["exhaustion_events"] for p in pools]
        pool_sizes = [p["pool_size"] for p in pools]

        container_cpu: dict[str, list[float]] = {}
        container_mem: dict[str, list[float]] = {}
        for r in rows:
            for cname, cvals in (r.get("docker") or {}).items():
                if cvals.get("cpu_pct") is not None:
                    container_cpu.setdefault(cname, []).append(float(cvals["cpu_pct"]))
                if cvals.get("mem_mb") is not None:
                    container_mem.setdefault(cname, []).append(float(cvals["mem_mb"]))

        docker_summary = {}
        for cname in sorted(set(container_cpu) | set(container_mem)):
            cpus = container_cpu.get(cname, [])
            mems = container_mem.get(cname, [])
            docker_summary[cname] = {
                "cpu_pct_mean": round(float(np.mean(cpus)), 2) if cpus else None,
                "cpu_pct_max": round(float(np.max(cpus)), 2) if cpus else None,
                "mem_mb_mean": round(float(np.mean(mems)), 2) if mems else None,
                "mem_mb_max": round(float(np.max(mems)), 2) if mems else None,
            }

        host_max = round(float(np.max(host_cpus)), 2) if host_cpus else None
        k6_max = round(float(np.max(k6_cpus)), 2) if k6_cpus else None
        out[step] = {
            "samples": len(rows),
            "host_cpu_mean_pct": round(float(np.mean(host_cpus)), 2) if host_cpus else None,
            "host_cpu_max_pct": host_max,
            "k6_cpu_host_mean_pct": round(float(np.mean(k6_cpus)), 2) if k6_cpus else None,
            "k6_cpu_host_max_pct": k6_max,
            "k6_rss_max_mb": round(float(np.max(k6_rss)), 2) if k6_rss else None,
            "generator_or_host_over_70pct": bool((host_max is not None and host_max > 70.0) or (k6_max is not None and k6_max > 70.0)),
            "db_pool": {
                "pool_size": pool_sizes[-1] if pool_sizes else None,
                "in_use_mean": round(float(np.mean(in_use)), 2) if in_use else None,
                "in_use_max": int(np.max(in_use)) if in_use else None,
                "waiting_mean": round(float(np.mean(waiting)), 2) if waiting else None,
                "waiting_max": int(np.max(waiting)) if waiting else None,
                "exhaustion_events_start": exh[0] if exh else None,
                "exhaustion_events_end": exh[-1] if exh else None,
                "exhaustion_events_delta": (exh[-1] - exh[0]) if len(exh) >= 2 else (exh[0] if exh else 0),
            },
            "containers": docker_summary,
        }
    return out
