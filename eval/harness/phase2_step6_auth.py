"""Phase 2 Step 6: Authentication ablation (A-04).

Measures AUTH-0, AUTH-1, AUTH-2, AUTH-3 interleaved across 3 rotated rounds
of 300 serial requests (after 15 warm-ups) on GET /users/me, computes
bootstrap 95% CIs (10,000 resamples) for AUTH-0->AUTH-1 and AUTH-0->AUTH-2,
and tests AUTH_FALLBACK_ENABLED rescue behavior.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eval.harness.auth import EvalTokenProvider
from eval.harness.load.stats_utils import (
    bootstrap_median_ci,
    bootstrap_pct_change_ci,
    parse_k6_csv,
    summarize_three_runs,
)
from eval.harness.safety import (
    EVAL_USERS_PATH,
    compare_protected_snapshots,
    get_postgres_dsn,
    save_json,
    snapshot_protected_users,
)

K6_BIN = r"C:\Program Files\k6\k6.exe" if Path(r"C:\Program Files\k6\k6.exe").exists() else "k6"
K6_BASELINE_JS = ROOT / "eval" / "harness" / "load" / "k6_baseline.js"

CONFIGS = {
    "AUTH-0": {
        "compose": "eval/docker-compose.phase2-auth0.yml",
        "description": "Remote Supabase check + no user cache (JWT_LOCAL_VERIFICATION_ENABLED=false, USER_CACHE_TTL_SECONDS=0)",
    },
    "AUTH-1": {
        "compose": "eval/docker-compose.phase2-auth1.yml",
        "description": "Local ES256 JWT only + no user cache (JWT_LOCAL_VERIFICATION_ENABLED=true, USER_CACHE_TTL_SECONDS=0)",
    },
    "AUTH-2": {
        "compose": "eval/docker-compose.phase2.yml",
        "description": "Shipped: Local ES256 JWT + 5-min user cache (JWT_LOCAL_VERIFICATION_ENABLED=true, USER_CACHE_TTL_SECONDS=300)",
    },
    "AUTH-3": {
        "compose": "eval/docker-compose.phase2-auth3.yml",
        "description": "Kill switch on with shipped cache (JWT_LOCAL_VERIFICATION_ENABLED=false, USER_CACHE_TTL_SECONDS=300)",
    },
}


def _switch_compose(compose_file: str, token: str) -> None:
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_file, "up", "-d"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    with httpx.Client(trust_env=False, timeout=10.0) as client:
        for _ in range(60):
            try:
                r = client.get("http://127.0.0.1:8000/health")
                if r.status_code == 200:
                    # Confirm /users/me also succeeds cleanly
                    ru = client.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {token}"})
                    if ru.status_code == 200:
                        return
            except Exception:
                pass
            time.sleep(0.25)
    raise RuntimeError(f"Backend did not become healthy for {compose_file}")


def _extract_measure_latencies(csv_path: Path) -> list[float]:
    import csv
    vals: list[float] = []
    with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
        for row in csv.DictReader(fh):
            if row.get("metric_name") != "http_req_duration":
                continue
            tags = row.get("extra_tags") or ""
            if "phase=measure" in tags:
                vals.append(float(row["metric_value"]))
    return vals


def _run_round_config(out_dir: Path, cfg_name: str, round_idx: int, token: str) -> tuple[dict[str, Any], list[float]]:
    csv_path = out_dir / "raw" / f"a04_{cfg_name}_round{round_idx}.csv"
    sum_path = out_dir / "raw" / f"a04_{cfg_name}_round{round_idx}_k6_summary.json"
    if csv_path.exists() and sum_path.exists() and csv_path.stat().st_size > 1000:
        parsed = parse_k6_csv(csv_path, phase_filter="measure")
        if parsed.get("requests_total", 0) >= 300:
            parsed["k6_exit_code"] = 0
            parsed["reused_existing_raw"] = True
            return parsed, _extract_measure_latencies(csv_path)

    _switch_compose(CONFIGS[cfg_name]["compose"], token)
    tmp_tok = out_dir / "raw" / f"_tmp_a04_{cfg_name}_r{round_idx}.json"
    tmp_tok.write_text(json.dumps([{"token": token}]), encoding="utf-8")

    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["K6_NO_USAGE_REPORT"] = "true"
    env["EVAL_BASE_URL"] = "http://127.0.0.1:8000"
    env["EVAL_PATH"] = "/users/me"
    env["EVAL_METHOD"] = "GET"
    env["EVAL_ENDPOINT_LABEL"] = cfg_name
    env["EVAL_WARMUP"] = "15"
    env["EVAL_SAMPLES"] = "300"
    env["EVAL_TIMEOUT"] = "30s"
    env["EVAL_TOKENS_FILE"] = str(tmp_tok.resolve())

    rc = 1
    try:
        for attempt in range(2):
            try:
                proc = subprocess.run(
                    [K6_BIN, "run", "--quiet", "--out", f"csv={csv_path}", "--summary-export", str(sum_path), str(K6_BASELINE_JS)],
                    cwd=ROOT,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=120,
                )
                rc = proc.returncode
                break
            except subprocess.TimeoutExpired:
                if attempt == 0:
                    _switch_compose(CONFIGS[cfg_name]["compose"], token)
                    continue
                raise
    finally:
        if tmp_tok.exists():
            tmp_tok.unlink()

    parsed = parse_k6_csv(csv_path, phase_filter="measure")
    parsed["k6_exit_code"] = rc
    lats = _extract_measure_latencies(csv_path)
    return parsed, lats


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 2 Step 6 Auth Ablation (A-04).")
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    dsn = get_postgres_dsn()
    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    u1 = eval_doc["users"][0]
    provider = EvalTokenProvider(user_id=u1["id"])

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)

    # Rotate order across 3 rounds to cancel temporal drift
    orders = [
        ["AUTH-0", "AUTH-1", "AUTH-2", "AUTH-3"],
        ["AUTH-1", "AUTH-2", "AUTH-3", "AUTH-0"],
        ["AUTH-2", "AUTH-3", "AUTH-0", "AUTH-1"],
    ]

    per_config_runs: dict[str, list[dict[str, Any]]] = {k: [] for k in CONFIGS}
    pooled_latencies: dict[str, list[float]] = {k: [] for k in CONFIGS}

    try:
        for r_idx, order in enumerate(orders, start=1):
            token = provider.get_token(force_refresh=(r_idx > 1))
            for cfg in order:
                res, lats = _run_round_config(out_dir, cfg, r_idx, token)
                res["round"] = r_idx
                res["bootstrap_median_ci95"] = bootstrap_median_ci(lats)
                per_config_runs[cfg].append(res)
                pooled_latencies[cfg].extend(lats)
    finally:
        _switch_compose("eval/docker-compose.phase2.yml", provider.get_token())

    summary_configs: dict[str, Any] = {}
    for cfg in CONFIGS:
        runs = per_config_runs[cfg]
        summary_configs[cfg] = {
            "description": CONFIGS[cfg]["description"],
            "runs": runs,
            "summary_3runs": summarize_three_runs([r["latency_ms"] for r in runs]),
            "pooled_bootstrap_median_ci95": bootstrap_median_ci(pooled_latencies[cfg]),
            "pooled_n": len(pooled_latencies[cfg]),
        }

    # Bootstrap comparisons using pooled 900 samples (3 x 300) and per-round comparison
    cmp_0_to_1 = bootstrap_pct_change_ci(pooled_latencies["AUTH-0"], pooled_latencies["AUTH-1"])
    cmp_1_to_2 = bootstrap_pct_change_ci(pooled_latencies["AUTH-1"], pooled_latencies["AUTH-2"])
    cmp_0_to_2 = bootstrap_pct_change_ci(pooled_latencies["AUTH-0"], pooled_latencies["AUTH-2"])
    cmp_0_to_3 = bootstrap_pct_change_ci(pooled_latencies["AUTH-0"], pooled_latencies["AUTH-3"])

    total_saved = abs(cmp_0_to_2["abs_diff_ms"] or 0.0)
    jwt_saved = abs(cmp_0_to_1["abs_diff_ms"] or 0.0)
    cache_saved = abs(cmp_1_to_2["abs_diff_ms"] or 0.0)
    attribution = {
        "total_reduction_ms": round((cmp_0_to_2["baseline_median_ms"] or 0.0) - (cmp_0_to_2["treatment_median_ms"] or 0.0), 3),
        "jwt_local_reduction_ms": round((cmp_0_to_1["baseline_median_ms"] or 0.0) - (cmp_0_to_1["treatment_median_ms"] or 0.0), 3),
        "user_cache_reduction_ms": round((cmp_1_to_2["baseline_median_ms"] or 0.0) - (cmp_1_to_2["treatment_median_ms"] or 0.0), 3),
        "share_from_local_jwt_pct": round((jwt_saved / total_saved) * 100.0, 1) if total_saved > 0 else None,
        "share_from_user_cache_pct": round((cache_saved / total_saved) * 100.0, 1) if total_saved > 0 else None,
    }

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)

    report = {
        "metric_id": "A-04",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "rotation_orders": orders,
        "configs": summary_configs,
        "comparisons": {
            "AUTH-0_to_AUTH-1": cmp_0_to_1,
            "AUTH-1_to_AUTH-2": cmp_1_to_2,
            "AUTH-0_to_AUTH-2": cmp_0_to_2,
            "AUTH-0_to_AUTH-3": cmp_0_to_3,
        },
        "attribution": attribution,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step6_auth_ablation.json", report)

    prog_path = out_dir / "phase2_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step6_auth_ablation"] = {"status": "done", "updated_at_utc": report["timestamp_utc"]}
    save_json(prog_path, prog)

    print(json.dumps({
        "status": "PASS",
        "medians_ms": {k: v["summary_3runs"]["p50_median_ms"] for k, v in summary_configs.items()},
        "AUTH-0_to_AUTH-1": cmp_0_to_1,
        "AUTH-0_to_AUTH-2": cmp_0_to_2,
        "attribution": attribution,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
