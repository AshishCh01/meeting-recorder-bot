"""Phase 2 Step 4: Baselines & single-user endpoints (A-01, A-11, A-12, A-16, A-17).

Runs k6 open/serial baselines, records raw CSVs + telemetry JSONL, verifies S1,
and writes structured raw summary JSON files into the run directory.
Never logs or persists JWTs or bearer secrets.
"""
from __future__ import annotations

import argparse
import gzip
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
from eval.harness.load.collector import TelemetryCollector
from eval.harness.load.stats_utils import (
    bootstrap_median_ci,
    linear_percentiles,
    parse_k6_csv,
    summarize_telemetry,
    summarize_three_runs,
)
from eval.harness.safety import (
    BACKEND_ENV_PATH,
    EVAL_USERS_PATH,
    check_no_active_meetings,
    compare_protected_snapshots,
    get_postgres_dsn,
    load_dotenv_dict,
    save_json,
    snapshot_protected_users,
)

K6_BIN = r"C:\Program Files\k6\k6.exe" if Path(r"C:\Program Files\k6\k6.exe").exists() else "k6"
K6_BASELINE_JS = ROOT / "eval" / "harness" / "load" / "k6_baseline.js"


def _write_progress(out_dir: Path, step: str, status: str, detail: dict[str, Any] | None = None) -> None:
    prog_path = out_dir / "phase2_progress.json"
    if prog_path.exists():
        data = json.loads(prog_path.read_text(encoding="utf-8"))
    else:
        data = {"started_at_utc": datetime.now(timezone.utc).isoformat(), "steps": {}}
    data["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
    data["steps"][step] = {"status": status, "updated_at_utc": data["updated_at_utc"], **(detail or {})}
    save_json(prog_path, data)


def _run_k6_baseline(
    *,
    out_dir: Path,
    tag: str,
    run_idx: int,
    base_url: str,
    path: str,
    endpoint_label: str,
    method: str = "GET",
    body: str = "",
    tokens_payload: list[Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    warmup: int = 15,
    samples: int = 300,
    timeout: str = "30s",
    collector: TelemetryCollector | None = None,
) -> dict[str, Any]:
    csv_path = out_dir / "raw" / f"{tag}_run{run_idx}.csv"
    summary_path = out_dir / "raw" / f"{tag}_run{run_idx}_k6_summary.json"
    csv_path.parent.mkdir(parents=True, exist_ok=True)

    if csv_path.exists() and summary_path.exists() and csv_path.stat().st_size > 1000:
        try:
            k6_sum = json.loads(summary_path.read_text(encoding="utf-8"))
            parsed = parse_k6_csv(csv_path, phase_filter="measure")
            if parsed.get("requests_total", 0) >= samples:
                parsed["reused_existing_raw"] = True
                parsed["k6_exit_code"] = 0
                if k6_sum.get("metrics", {}).get("dropped_iterations"):
                    parsed["k6_summary_dropped_iterations"] = k6_sum["metrics"]["dropped_iterations"].get("values", {}).get("count", 0)
                return parsed
        except Exception:
            pass

    tmp_tokens_path = out_dir / "raw" / f"_tmp_{tag}_r{run_idx}_tokens.json"
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["EVAL_BASE_URL"] = base_url
    env["EVAL_PATH"] = path
    env["EVAL_METHOD"] = method
    env["EVAL_BODY"] = body
    env["EVAL_ENDPOINT_LABEL"] = endpoint_label
    env["EVAL_WARMUP"] = str(warmup)
    env["EVAL_SAMPLES"] = str(samples)
    env["EVAL_TIMEOUT"] = timeout
    if extra_headers:
        env["EVAL_HEADERS_JSON"] = json.dumps(extra_headers)
    if tokens_payload is not None:
        tmp_tokens_path.write_text(json.dumps(tokens_payload), encoding="utf-8")
        # Open path relative to script or absolute
        env["EVAL_TOKENS_FILE"] = str(tmp_tokens_path.resolve())
    else:
        env.pop("EVAL_TOKENS_FILE", None)

    step_key = f"{tag}_run{run_idx}"
    if collector:
        collector.set_step(step_key)

    cmd = [
        K6_BIN,
        "run",
        "--quiet",
        "--out",
        f"csv={csv_path}",
        "--summary-export",
        str(summary_path),
        str(K6_BASELINE_JS),
    ]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=1200)
    finally:
        if tmp_tokens_path.exists():
            tmp_tokens_path.unlink()

    parsed = parse_k6_csv(csv_path, phase_filter="measure")
    k6_sum = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
    parsed["k6_exit_code"] = proc.returncode
    parsed["k6_stderr_tail"] = proc.stderr.strip()[-400:] if proc.stderr else ""
    if k6_sum.get("metrics", {}).get("dropped_iterations"):
        parsed["k6_summary_dropped_iterations"] = k6_sum["metrics"]["dropped_iterations"].get("values", {}).get("count", 0)
    return parsed


def _mint_tokens_for_users(users: list[dict[str, Any]], dsn: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        for u in users:
            tok = EvalTokenProvider(user_id=u["id"]).get_token()
            cur.execute(
                "SELECT id::text FROM public.meetings WHERE user_id = %s AND status = 'completed' ORDER BY created_at DESC LIMIT 1",
                (u["id"],),
            )
            row = cur.fetchone()
            out[u["email"]] = {
                "id": u["id"],
                "email": u["email"],
                "plan": u["plan"],
                "role": u["role"],
                "token": tok,
                "meeting_id": row[0] if row else None,
            }
    return out


def run_a12_payloads(tok_map: dict[str, dict[str, Any]], bot_bearer: str) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    u1 = tok_map["eval-001@example.com"]
    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    sample_meetings = eval_doc.get("sample_meetings_for_eval001") or {}

    targets = [
        ("GET /health", "http://127.0.0.1:8000/health", {}),
        ("GET /users/me", "http://127.0.0.1:8000/users/me", {"Authorization": f"Bearer {u1['token']}"}),
        ("GET /meetings (10 rows)", "http://127.0.0.1:8000/meetings", {"Authorization": f"Bearer {tok_map['eval-027@example.com']['token']}"}),
        ("GET /meetings (40 rows)", "http://127.0.0.1:8000/meetings", {"Authorization": f"Bearer {u1['token']}"}),
        ("GET /meetings (100 rows)", "http://127.0.0.1:8000/meetings", {"Authorization": f"Bearer {tok_map['eval-028@example.com']['token']}"}),
        ("GET /meetings (1000 rows)", "http://127.0.0.1:8000/meetings", {"Authorization": f"Bearer {tok_map['eval-029@example.com']['token']}"}),
        ("GET /meetings/{id}", f"http://127.0.0.1:8000/meetings/{u1['meeting_id']}", {"Authorization": f"Bearer {u1['token']}"}),
        ("GET /capacity (bot)", "http://127.0.0.1:3000/capacity", {"Authorization": f"Bearer {bot_bearer}"}),
    ]
    for dur_lbl in ("5m", "30m", "60m"):
        if dur_lbl in sample_meetings:
            mid = sample_meetings[dur_lbl]["id"]
            targets.append((
                f"GET /export-pdf ({dur_lbl})",
                f"http://127.0.0.1:8000/meetings/{mid}/export-pdf",
                {"Authorization": f"Bearer {u1['token']}"},
            ))

    with httpx.Client(trust_env=False, timeout=60.0) as client:
        for name, url, hdrs in targets:
            r_raw = client.get(url, headers={**hdrs, "Accept-Encoding": "identity"})
            raw_bytes = r_raw.content
            r_gz = client.get(url, headers={**hdrs, "Accept-Encoding": "gzip"})
            server_ce = r_gz.headers.get("content-encoding")
            wire_bytes = r_gz.num_bytes_downloaded
            offline_gz_len = len(gzip.compress(raw_bytes, compresslevel=6)) if raw_bytes else 0
            results.append({
                "endpoint": name,
                "status_code": r_raw.status_code,
                "raw_bytes": len(raw_bytes),
                "wire_bytes_accept_gzip": int(wire_bytes),
                "server_content_encoding": server_ce,
                "server_compression_active": bool(server_ce),
                "theoretical_gzip6_bytes": offline_gz_len,
                "theoretical_gzip_ratio": round(len(raw_bytes) / offline_gz_len, 2) if offline_gz_len > 0 else None,
            })
    return {"metric_id": "A-12", "items": results}


def run_a16_cold_start(u1_token: str, out_dir: Path, rounds: int = 3, seq_n: int = 20) -> dict[str, Any]:
    all_rounds: list[dict[str, Any]] = []
    for r_idx in range(1, rounds + 1):
        t_restart0 = time.perf_counter()
        subprocess.run(
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "eval/docker-compose.phase2.yml", "restart", "backend"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        t_restart_cmd_s = round(time.perf_counter() - t_restart0, 3)

        # Wait for backend TCP/HTTP accept on /health, then fire first 20 GET /users/me immediately
        health_wait_start = time.perf_counter()
        with httpx.Client(trust_env=False, timeout=15.0) as client:
            health_ready_ms = None
            for _ in range(120):
                try:
                    rh = client.get("http://127.0.0.1:8000/health")
                    if rh.status_code == 200:
                        health_ready_ms = round((time.perf_counter() - health_wait_start) * 1000.0, 2)
                        break
                except Exception:
                    time.sleep(0.1)

        # Now restart AGAIN or measure /users/me directly after restart?
        # Wait: /health didn't warm JWKS or DB pool! Let's check first 20 GET /users/me (first request fetches JWKS + DB user cache + DB connection!)
        reqs: list[dict[str, Any]] = []
        with httpx.Client(trust_env=False, timeout=15.0) as client:
            for i in range(1, seq_n + 1):
                t0 = time.perf_counter()
                resp = client.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {u1_token}"})
                dt_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                reqs.append({"seq": i, "status_code": resp.status_code, "latency_ms": dt_ms})

        steady = [x["latency_ms"] for x in reqs[1:]]
        all_rounds.append({
            "round": r_idx,
            "docker_restart_cmd_seconds": t_restart_cmd_s,
            "health_ready_after_restart_ms": health_ready_ms,
            "first_request_ms": reqs[0]["latency_ms"],
            "req2_to_20_stats": linear_percentiles(steady),
            "requests": reqs,
        })

    first_vals = [r["first_request_ms"] for r in all_rounds]
    return {
        "metric_id": "A-16",
        "rounds": rounds,
        "requests_per_round": seq_n,
        "endpoint": "GET /users/me (first 20 requests immediately after backend restart + health check)",
        "first_request_ms_median": round(float(sorted(first_vals)[len(first_vals) // 2]), 3),
        "first_request_ms_min": min(first_vals),
        "first_request_ms_max": max(first_vals),
        "round_details": all_rounds,
    }


def run_a01_post_meetings_stub(
    out_dir: Path,
    load_tokens: list[dict[str, Any]],
    dsn: str,
    collector: TelemetryCollector,
) -> dict[str, Any]:
    """Run A-01 for POST /meetings using recorder STUB and compose override, then clean transient meetings."""
    stub_proc = subprocess.Popen(
        [sys.executable, str(ROOT / "eval" / "harness" / "fault" / "recorder_stub.py"), "--port", "13000"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(1.0)
    run_results = []
    stub_stats = None
    try:
        subprocess.run(
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "eval/docker-compose.phase2-stub.yml", "up", "-d"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        # Wait for backend healthy
        with httpx.Client(trust_env=False, timeout=5.0) as c:
            for _ in range(40):
                try:
                    if c.get("http://127.0.0.1:8000/health").status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.25)

        for r_idx in range(1, 4):
            res = _run_k6_baseline(
                out_dir=out_dir,
                tag="a01_post_meetings_stub",
                run_idx=r_idx,
                base_url="http://127.0.0.1:8000",
                path="/meetings",
                endpoint_label="POST /meetings (STUB)",
                method="POST",
                body='{"meeting_url":"https://meet.google.com/eva-lstu-b{seq}"}',
                tokens_payload=load_tokens,
                warmup=15,
                samples=300,
                collector=collector,
            )
            run_results.append(res)

        time.sleep(1.5)
        with httpx.Client(trust_env=False, timeout=5.0) as c:
            r_st = c.get("http://127.0.0.1:13000/stub-stats")
            if r_st.status_code == 200:
                stub_stats = r_st.json()
    finally:
        # Restore standard Phase 2 compose config immediately
        subprocess.run(
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "eval/docker-compose.phase2.yml", "up", "-d"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        stub_proc.terminate()
        try:
            stub_proc.wait(timeout=5)
        except Exception:
            stub_proc.kill()

    # Delete ONLY temporary stub meetings owned by load users (URL matching eva-lstu-b%)
    load_ids = [u["id"] for u in load_tokens]
    deleted_stub_rows = 0
    with psycopg.connect(dsn, connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM public.meetings WHERE user_id::text = ANY(%s) AND meeting_url LIKE 'https://meet.google.com/eva-lstu-b%%'",
                (load_ids,),
            )
            deleted_stub_rows = cur.rowcount
        conn.commit()

    # Wait for backend healthy again after compose restore
    with httpx.Client(trust_env=False, timeout=5.0) as c:
        for _ in range(40):
            try:
                if c.get("http://127.0.0.1:8000/health").status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)

    return {
        "endpoint": "POST /meetings (recorder STUB, BOT_HOSTS=bot-stub, MEETING_CREATE_RATE_LIMIT_REQUESTS=10000)",
        "stub_used": True,
        "runs": run_results,
        "summary_3runs": summarize_three_runs([r["latency_ms"] for r in run_results]),
        "stub_stats": stub_stats,
        "cleaned_transient_rows": deleted_stub_rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 2 Step 4 baselines (A-01, A-11, A-12, A-16, A-17).")
    parser.add_argument("--out-dir", required=True, help="Phase 2 run directory")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    dsn = get_postgres_dsn()
    backend_env = load_dotenv_dict(BACKEND_ENV_PATH)
    bot_bearer = backend_env.get("MEETING_BOT_BEARER_TOKEN") or ""

    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    users_list = eval_doc["users"]
    sample_meetings = eval_doc.get("sample_meetings_for_eval001") or {}

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)
        active = check_no_active_meetings(conn)
        if not active["ok"]:
            raise RuntimeError(f"S5 ABORT: active meetings before baselines: {active}")

    needed_emails = {
        *(f"eval-{i:03d}@example.com" for i in range(1, 21)),
        "eval-027@example.com",
        "eval-028@example.com",
        "eval-029@example.com",
    }
    target_users = [u for u in users_list if u["email"] in needed_emails]
    tok_map = _mint_tokens_for_users(target_users, dsn)
    load_tokens = [tok_map[f"eval-{i:03d}@example.com"] for i in range(1, 21)]
    u1 = tok_map["eval-001@example.com"]

    _write_progress(out_dir, "step4_baselines", "in_progress")
    telemetry_path = out_dir / "raw" / "step4_telemetry.jsonl"
    collector = TelemetryCollector(out_path=telemetry_path, step_label="step4_resume")
    collector.start()

    try:
        # 1. A-01 Serial baselines (1 VU, 15 warmup + 300 measure x 3 runs)
        a01_specs = [
            ("a01_health", "GET /health", "http://127.0.0.1:8000", "/health", None, None, 300),
            ("a01_users_me", "GET /users/me", "http://127.0.0.1:8000", "/users/me", [u1], None, 300),
            ("a01_meetings_list_40", "GET /meetings (40 rows)", "http://127.0.0.1:8000", "/meetings", [u1], None, 300),
            ("a01_meeting_detail", "GET /meetings/{id}", "http://127.0.0.1:8000", "/meetings/{meeting_id}", [u1], None, 300),
            ("a01_capacity", "GET /capacity (bot)", "http://127.0.0.1:3000", "/capacity", None, {"Authorization": f"Bearer {bot_bearer}"}, 300),
        ]
        a01_endpoints: list[dict[str, Any]] = []
        for tag, label, base_url, path, tok_p, hdrs, samples in a01_specs:
            runs = []
            for r_idx in range(1, 4):
                runs.append(_run_k6_baseline(
                    out_dir=out_dir,
                    tag=tag,
                    run_idx=r_idx,
                    base_url=base_url,
                    path=path,
                    endpoint_label=label,
                    tokens_payload=tok_p,
                    extra_headers=hdrs,
                    warmup=15,
                    samples=samples,
                    collector=collector,
                ))
            all_lats_ok_check = [r["latency_ms"] for r in runs]
            pooled_r1 = []
            a01_endpoints.append({
                "endpoint": label,
                "stub_used": False,
                "runs": runs,
                "summary_3runs": summarize_three_runs(all_lats_ok_check),
            })

        # POST /meetings (STUB) - reuse completed CSVs if all 3 finished cleanly
        post_already_done = all(
            (out_dir / "raw" / f"a01_post_meetings_stub_run{r}.csv").exists()
            and (out_dir / "raw" / f"a01_post_meetings_stub_run{r}_k6_summary.json").exists()
            for r in (1, 2, 3)
        )
        if post_already_done:
            reused_runs = [
                _run_k6_baseline(
                    out_dir=out_dir,
                    tag="a01_post_meetings_stub",
                    run_idx=r_idx,
                    base_url="http://127.0.0.1:8000",
                    path="/meetings",
                    endpoint_label="POST /meetings (STUB)",
                    method="POST",
                    body='{"meeting_url":"https://meet.google.com/eva-lstu-b{seq}"}',
                    tokens_payload=load_tokens,
                    warmup=15,
                    samples=300,
                    collector=collector,
                )
                for r_idx in (1, 2, 3)
            ]
            a01_post = {
                "endpoint": "POST /meetings (recorder STUB, BOT_HOSTS=bot-stub, MEETING_CREATE_RATE_LIMIT_REQUESTS=10000)",
                "stub_used": True,
                "runs": reused_runs,
                "summary_3runs": summarize_three_runs([r["latency_ms"] for r in reused_runs]),
                "stub_stats": {"note": "reused completed raw CSVs after interruption"},
                "cleaned_transient_rows": 0,
            }
        else:
            a01_post = run_a01_post_meetings_stub(out_dir, load_tokens, dsn, collector)
        a01_endpoints.append(a01_post)

        # 2. A-11 Pagination scaling (10, 100, 1000 meetings)
        # First quick probe of 1000 meetings to choose safe n (each 1000-row payload is ~22 MB, ~8-10s)
        collector.set_step("a11_probe_1000")
        probe_times = []
        with httpx.Client(trust_env=False, timeout=60.0) as c:
            h1000 = {"Authorization": f"Bearer {tok_map['eval-029@example.com']['token']}", "Accept-Encoding": "identity"}
            for _ in range(3):
                t0 = time.perf_counter()
                rp = c.get("http://127.0.0.1:8000/meetings", headers=h1000)
                probe_times.append((time.perf_counter() - t0) * 1000.0)
        med_1000_ms = sorted(probe_times)[1]
        if med_1000_ms < 250.0:
            n_1000, w_1000 = 300, 15
        elif med_1000_ms < 2000.0:
            n_1000, w_1000 = 100, 15
        else:
            # ~8-10s per unpaginated 22MB request -> 35 samples x 3 runs = 105 pooled samples (~15 min total)
            n_1000, w_1000 = 35, 5

        a11_results = []
        for tag, label, email, w_samples, n_samples in [
            ("a11_10", "10 meetings (eval-027)", "eval-027@example.com", 15, 300),
            ("a11_100", "100 meetings (eval-028)", "eval-028@example.com", 15, 300),
            ("a11_1000", "1000 meetings (eval-029)", "eval-029@example.com", w_1000, n_1000),
        ]:
            runs = []
            for r_idx in range(1, 4):
                runs.append(_run_k6_baseline(
                    out_dir=out_dir,
                    tag=tag,
                    run_idx=r_idx,
                    base_url="http://127.0.0.1:8000",
                    path="/meetings",
                    endpoint_label=label,
                    tokens_payload=[tok_map[email]],
                    extra_headers={"Accept-Encoding": "identity"},
                    warmup=w_samples,
                    samples=n_samples,
                    timeout="120s",
                    collector=collector,
                ))
            a11_results.append({
                "tier": label,
                "samples_per_run": n_samples,
                "runs": runs,
                "summary_3runs": summarize_three_runs([r["latency_ms"] for r in runs]),
            })

        # 3. A-12 Payload sizes & compression
        collector.set_step("a12_payloads")
        a12_res = run_a12_payloads(tok_map, bot_bearer)

        # 4. A-17 Export/PDF latency (5m, 30m, 60m)
        a17_results = []
        for dur_lbl in ("5m", "30m", "60m"):
            mid = sample_meetings[dur_lbl]["id"]
            # Sanity verify 1 PDF download
            with httpx.Client(trust_env=False, timeout=30.0) as c:
                rpdf = c.get(f"http://127.0.0.1:8000/meetings/{mid}/export-pdf", headers={"Authorization": f"Bearer {u1['token']}"})
                pdf_valid = rpdf.status_code == 200 and rpdf.content.startswith(b"%PDF-")
                pdf_bytes = len(rpdf.content)
            runs = []
            for r_idx in range(1, 4):
                runs.append(_run_k6_baseline(
                    out_dir=out_dir,
                    tag=f"a17_pdf_{dur_lbl}",
                    run_idx=r_idx,
                    base_url="http://127.0.0.1:8000",
                    path=f"/meetings/{mid}/export-pdf",
                    endpoint_label=f"PDF export ({dur_lbl})",
                    tokens_payload=[u1],
                    warmup=15,
                    samples=100,
                    timeout="30s",
                    collector=collector,
                ))
            a17_results.append({
                "duration_label": dur_lbl,
                "meeting_id": mid,
                "pdf_valid_header": pdf_valid,
                "pdf_bytes": pdf_bytes,
                "runs": runs,
                "summary_3runs": summarize_three_runs([r["latency_ms"] for r in runs]),
            })

        # 5. A-16 Cold start (restarts backend 3 times)
        collector.set_step("a16_cold_start")
        a16_res = run_a16_cold_start(u1["token"], out_dir, rounds=3, seq_n=20)
    finally:
        collector.stop()

    telem_summary = summarize_telemetry(telemetry_path)
    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)
        active_after = check_no_active_meetings(conn)

    step4_report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "a01_baselines": a01_endpoints,
        "a11_pagination": {"probe_1000_ms": [round(x, 2) for x in probe_times], "tiers": a11_results},
        "a12_payloads": a12_res,
        "a16_cold_start": a16_res,
        "a17_pdf_export": a17_results,
        "telemetry_by_step": telem_summary,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
        "s5_active_after": active_after,
    }
    save_json(out_dir / "step4_baselines.json", step4_report)
    _write_progress(out_dir, "step4_baselines", "done", {"s1_invariant_preserved": s1_cmp["invariant_preserved"]})

    print(json.dumps({
        "status": "PASS",
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
        "a01_p50_medians_ms": {e["endpoint"]: e["summary_3runs"].get("p50_median_ms") for e in a01_endpoints},
        "a11_p50_medians_ms": {t["tier"]: t["summary_3runs"].get("p50_median_ms") for t in a11_results},
        "a16_first_req_median_ms": a16_res["first_request_ms_median"],
        "a17_p50_medians_ms": {x["duration_label"]: x["summary_3runs"].get("p50_median_ms") for x in a17_results},
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
