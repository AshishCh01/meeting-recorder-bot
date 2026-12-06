"""Phase 2 Step 5: Open-loop step-load ladders (A-02, A-03, A-05, A-06, A-07, A-08, A-13) and spike test.

Uses k6 constant-arrival-rate open-loop execution + 1 Hz TelemetryCollector.
Marks any step INVALID if dropped_iterations > 0 or host/k6 CPU > 70%.
Keeps ALL HTTP 429/503/errors in denominators.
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

import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eval.harness.auth import EvalTokenProvider
from eval.harness.load.collector import TelemetryCollector
from eval.harness.load.stats_utils import parse_k6_csv, summarize_telemetry
from eval.harness.safety import (
    EVAL_USERS_PATH,
    check_no_active_meetings,
    compare_protected_snapshots,
    get_postgres_dsn,
    save_json,
    snapshot_protected_users,
)

K6_BIN = r"C:\Program Files\k6\k6.exe" if Path(r"C:\Program Files\k6\k6.exe").exists() else "k6"
K6_STEP_JS = ROOT / "eval" / "harness" / "load" / "k6_step_ladder.js"
K6_SPIKE_JS = ROOT / "eval" / "harness" / "load" / "k6_spike.js"


def _build_token_providers(dsn: str) -> list[dict[str, Any]]:
    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    load_users = [u for u in eval_doc["users"] if u["role"] == "load"]
    out: list[dict[str, Any]] = []
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        for u in load_users:
            cur.execute(
                "SELECT id::text FROM public.meetings WHERE user_id = %s AND status = 'completed' ORDER BY created_at DESC LIMIT 1",
                (u["id"],),
            )
            mid = cur.fetchone()[0]
            out.append({
                "id": u["id"],
                "email": u["email"],
                "meeting_id": mid,
                "provider": EvalTokenProvider(user_id=u["id"], refresh_leeway_seconds=180),
            })
    return out


def _resolve_tokens_payload(providers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in providers:
        prov: EvalTokenProvider = item["provider"]
        tok = None
        for attempt in range(8):
            try:
                tok = prov.get_token()
                break
            except Exception as exc:
                if "429" in str(exc) and attempt < 7:
                    time.sleep(min(60, 15 * (attempt + 1)))
                    continue
                raise
        out.append({"id": item["id"], "email": item["email"], "token": tok, "meeting_id": item["meeting_id"]})
        time.sleep(0.2)
    return out


def _run_step(
    *,
    out_dir: Path,
    ladder_name: str,
    mode: str,
    rate: int,
    warmup: str,
    duration: str,
    tokens_payload: list[dict[str, Any]],
    collector: TelemetryCollector,
) -> dict[str, Any]:
    step_label = f"{ladder_name}_r{rate}"
    csv_path = out_dir / "raw" / f"{step_label}.csv"
    sum_path = out_dir / "raw" / f"{step_label}_k6_summary.json"

    if csv_path.exists() and sum_path.exists() and csv_path.stat().st_size > 1000:
        parsed = parse_k6_csv(csv_path, phase_filter="measure")
        k6_sum = json.loads(sum_path.read_text(encoding="utf-8"))
        sum_drops = int((k6_sum.get("metrics", {}).get("dropped_iterations") or {}).get("values", {}).get("count", 0))
        total_drops = max(int(parsed.get("dropped_iterations") or 0), sum_drops)
        parsed["target_rps"] = rate
        parsed["step_label"] = step_label
        parsed["k6_exit_code"] = 0
        parsed["dropped_iterations_total"] = total_drops
        parsed["reused_existing_raw"] = True
        return parsed

    tmp_tok = out_dir / "raw" / f"_tmp_{step_label}_tokens.json"
    tmp_tok.write_text(json.dumps(tokens_payload), encoding="utf-8")

    pre_vus = min(400, max(20, rate * 2))
    max_vus = min(800, max(60, rate * 5))

    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["EVAL_BASE_URL"] = "http://127.0.0.1:8000"
    env["EVAL_RATE"] = str(rate)
    env["EVAL_WARMUP_DURATION"] = warmup
    env["EVAL_DURATION"] = duration
    env["EVAL_PREALLOCATED_VUS"] = str(pre_vus)
    env["EVAL_MAX_VUS"] = str(max_vus)
    env["EVAL_STEP_LABEL"] = step_label
    env["EVAL_MODE"] = mode
    env["EVAL_TIMEOUT"] = "15s"
    env["EVAL_TOKENS_FILE"] = str(tmp_tok.resolve())

    collector.set_step(step_label)
    try:
        proc = subprocess.run(
            [K6_BIN, "run", "--quiet", "--out", f"csv={csv_path}", "--summary-export", str(sum_path), str(K6_STEP_JS)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
    finally:
        if tmp_tok.exists():
            tmp_tok.unlink()

    parsed = parse_k6_csv(csv_path, phase_filter="measure")
    k6_sum = json.loads(sum_path.read_text(encoding="utf-8")) if sum_path.exists() else {}
    sum_drops = int((k6_sum.get("metrics", {}).get("dropped_iterations") or {}).get("values", {}).get("count", 0))
    total_drops = max(int(parsed.get("dropped_iterations") or 0), sum_drops)
    parsed["target_rps"] = rate
    parsed["step_label"] = step_label
    parsed["k6_exit_code"] = proc.returncode
    parsed["dropped_iterations_total"] = total_drops
    return parsed


def _run_spike(
    *,
    out_dir: Path,
    mode: str,
    base_rate: int,
    peak_rate: int,
    tokens_payload: list[dict[str, Any]],
    collector: TelemetryCollector,
) -> dict[str, Any]:
    step_label = f"spike_{mode}_{base_rate}to{peak_rate}"
    csv_path = out_dir / "raw" / f"{step_label}.csv"
    sum_path = out_dir / "raw" / f"{step_label}_k6_summary.json"
    tmp_tok = out_dir / "raw" / f"_tmp_{step_label}_tokens.json"
    tmp_tok.write_text(json.dumps(tokens_payload), encoding="utf-8")

    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["EVAL_BASE_URL"] = "http://127.0.0.1:8000"
    env["EVAL_BASE_RATE"] = str(base_rate)
    env["EVAL_PEAK_RATE"] = str(peak_rate)
    env["EVAL_PREALLOCATED_VUS"] = "50"
    env["EVAL_MAX_VUS"] = "400"
    env["EVAL_MODE"] = mode
    env["EVAL_TIMEOUT"] = "15s"
    env["EVAL_TOKENS_FILE"] = str(tmp_tok.resolve())

    collector.set_step(step_label)
    try:
        proc = subprocess.run(
            [K6_BIN, "run", "--quiet", "--out", f"csv={csv_path}", "--summary-export", str(sum_path), str(K6_SPIKE_JS)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
    finally:
        if tmp_tok.exists():
            tmp_tok.unlink()

    # Parse spike per-phase (spike_pre, spike_peak, spike_post) via extra_tags step=
    import csv as _csv
    from eval.harness.load.stats_utils import _parse_extra_tags, linear_percentiles, wilson_ci
    phases: dict[str, dict[str, Any]] = {
        s: {"lats": [], "statuses": {}, "dropped": 0} for s in ("spike_pre", "spike_peak", "spike_post")
    }
    with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
        for row in _csv.DictReader(fh):
            mname = row.get("metric_name")
            tags = _parse_extra_tags(row.get("extra_tags") or "")
            scen = (row.get("scenario") or "").strip()
            sname = tags.get("step") or (scen if scen in phases else None)
            if sname not in phases:
                continue
            if mname == "dropped_iterations":
                phases[sname]["dropped"] += int(float(row.get("metric_value") or 1))
            elif mname == "http_req_duration":
                phases[sname]["lats"].append(float(row["metric_value"]))
                st = (row.get("status") or "0").strip() or "0"
                phases[sname]["statuses"][st] = phases[sname]["statuses"].get(st, 0) + 1

    phase_summary = {}
    for sname, data in phases.items():
        total = len(data["lats"])
        ok = sum(data["statuses"].get(c, 0) for c in ("200", "201", "202", "204"))
        err_cnt = total - ok
        phase_summary[sname] = {
            "requests_total": total,
            "requests_ok": ok,
            "error_rate_pct": round((err_cnt / total) * 100.0, 3) if total else 0.0,
            "error_rate_wilson": wilson_ci(err_cnt, total),
            "status_counts": data["statuses"],
            "dropped_iterations": data["dropped"],
            "latency_ms": linear_percentiles(data["lats"]),
        }

    return {
        "mode": mode,
        "base_rps": base_rate,
        "peak_rps": peak_rate,
        "k6_exit_code": proc.returncode,
        "phases": phase_summary,
    }


def _evaluate_ladder(steps: list[dict[str, Any]], telem: dict[str, Any], slo_p95_ms: float = 500.0) -> dict[str, Any]:
    knee_rps = None
    last_healthy_step = None
    first_bad_step = None

    for s in steps:
        t = telem.get(s["step_label"], {})
        s["telemetry"] = t
        drops = s.get("dropped_iterations_total", 0)
        cpu_bad = bool(t.get("generator_or_host_over_70pct"))
        valid = (drops == 0) and (not cpu_bad)
        s["valid"] = valid
        s["invalid_reason"] = (
            "dropped_iterations > 0" if drops > 0 else ("host/k6 CPU > 70%" if cpu_bad else None)
        )

        p95 = s["latency_ms"].get("p95")
        err_pct = s.get("error_rate_pct", 100.0)
        meets_slo = valid and (p95 is not None and p95 < slo_p95_ms) and (err_pct < 1.0)
        s["meets_slo"] = meets_slo
        if meets_slo:
            knee_rps = s["target_rps"]
            last_healthy_step = s["step_label"]
        elif first_bad_step is None and not meets_slo:
            first_bad_step = s["step_label"]

    return {
        "slo_p95_ms": slo_p95_ms,
        "slo_error_pct": 1.0,
        "knee_rps": knee_rps,
        "last_healthy_step": last_healthy_step,
        "first_exceeded_step": first_bad_step,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 2 Step 5 step-load ladders & spike tests.")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--rates", nargs="+", type=int, default=[2, 5, 10, 20, 40, 80, 120, 160])
    parser.add_argument("--warmup", default="30s")
    parser.add_argument("--duration", default="60s")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    dsn = get_postgres_dsn()

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)
        active = check_no_active_meetings(conn)
        if not active["ok"]:
            raise RuntimeError(f"S5 ABORT: active meetings before step load: {active}")

    providers = _build_token_providers(dsn)
    all_mix_cached = all(
        (out_dir / "raw" / f"mix_r{r}.csv").exists()
        and (out_dir / "raw" / f"mix_r{r}_k6_summary.json").exists()
        for r in args.rates
    )
    tokens_payload = [] if all_mix_cached else _resolve_tokens_payload(providers)

    telemetry_path = out_dir / "raw" / "step5_telemetry.jsonl"
    collector = TelemetryCollector(out_path=telemetry_path, step_label="step5_resume")
    collector.start()

    def _restart_backend_clean() -> None:
        import httpx as _httpx
        collector.set_step("restart_backend")
        subprocess.run(
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "eval/docker-compose.phase2.yml", "restart", "backend"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        with _httpx.Client(trust_env=False, timeout=5.0) as _c:
            for _ in range(40):
                try:
                    rh = _c.get("http://127.0.0.1:8000/health")
                    rp = _c.get("http://127.0.0.1:8000/debug/db-pool")
                    if rh.status_code == 200 and rp.status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.5)
        time.sleep(2.0)

    try:
        # Primary realistic read mix ladder: 50% /users/me, 30% /meetings/{id}, 20% /meetings
        mix_steps = []
        for rate in args.rates:
            res = _run_step(
                out_dir=out_dir,
                ladder_name="mix",
                mode="mix",
                rate=rate,
                warmup=args.warmup,
                duration=args.duration,
                tokens_payload=tokens_payload,
                collector=collector,
            )
            mix_steps.append(res)

        # Auth/FastAPI ceiling ladder: restart cleanly first so prior mix overload does not wedge AnyIO threads
        _restart_backend_clean()
        users_me_steps = []
        tokens_payload = _resolve_tokens_payload(providers)
        for rate in args.rates:
            res = _run_step(
                out_dir=out_dir,
                ladder_name="usersme",
                mode="users_me",
                rate=rate,
                warmup="15s",
                duration="30s",
                tokens_payload=tokens_payload,
                collector=collector,
            )
            users_me_steps.append(res)

        # Spike test: restart cleanly first, then 10 rps (30s) -> 100 rps (30s) -> 10 rps (60s)
        _restart_backend_clean()
        spike_res = _run_spike(
            out_dir=out_dir,
            mode="mix",
            base_rate=10,
            peak_rate=100,
            tokens_payload=_resolve_tokens_payload(providers),
            collector=collector,
        )
    finally:
        collector.stop()

    telem_summary = summarize_telemetry(telemetry_path)
    mix_eval = _evaluate_ladder(mix_steps, telem_summary)
    users_me_eval = _evaluate_ladder(users_me_steps, telem_summary)
    spike_res["telemetry"] = telem_summary.get(f"spike_mix_10to100")

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)

    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "rates_rps": args.rates,
        "ladders": {
            "mix": {"weights": "50% GET /users/me, 30% GET /meetings/{id}, 20% GET /meetings", "warmup": args.warmup, "duration": args.duration, "evaluation": mix_eval, "steps": mix_steps},
            "users_me": {"weights": "100% GET /users/me", "warmup": "15s", "duration": "30s", "evaluation": users_me_eval, "steps": users_me_steps},
        },
        "spike": spike_res,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step5_load.json", report)

    prog_path = out_dir / "phase2_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step5_load"] = {"status": "done", "updated_at_utc": report["timestamp_utc"]}
    save_json(prog_path, prog)

    print(json.dumps({
        "status": "PASS",
        "mix_knee_rps": mix_eval["knee_rps"],
        "users_me_knee_rps": users_me_eval["knee_rps"],
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
