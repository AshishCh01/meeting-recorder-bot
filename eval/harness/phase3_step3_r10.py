"""Phase 3 Step 3 (R-10): Overload, pool exhaustion, and unassisted recovery test.

Runs 3 restarts each of:
  - users_me @ 100 rps open-loop for 30s
  - mix (50% /users/me, 30% /meetings/{id}, 20% /meetings) @ 40 rps open-loop for 30s
During the 30s load AND for up to 10 minutes (600s) after load ends (without
restarting backend), polls /health every 1s, /debug/db-pool every 1s, /users/me
every 5s, and docker stats every 2s. Records exact timestamps and recovery times.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eval.harness.auth import EvalTokenProvider
from eval.harness.load.stats_utils import parse_k6_csv
from eval.harness.safety import (
    EVAL_USERS_PATH,
    compare_protected_snapshots,
    get_postgres_dsn,
    save_json,
    snapshot_protected_users,
)

K6_BIN = r"C:\Program Files\k6\k6.exe" if Path(r"C:\Program Files\k6\k6.exe").exists() else "k6"
K6_STEP_JS = ROOT / "eval" / "harness" / "load" / "k6_step_ladder.js"


def _restart_backend_clean() -> None:
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", "eval/docker-compose.phase2.yml", "restart", "backend"],
        cwd=ROOT, check=True, capture_output=True, text=True, timeout=120,
    )
    with httpx.Client(trust_env=False, timeout=5.0) as c:
        for _ in range(50):
            try:
                r1 = c.get("http://127.0.0.1:8000/health")
                r2 = c.get("http://127.0.0.1:8000/debug/db-pool")
                if r1.status_code == 200 and r2.status_code == 200:
                    time.sleep(2.0)
                    return
            except Exception:
                pass
            time.sleep(0.5)
    raise RuntimeError("Backend did not become healthy after restart")


def _mint_load_tokens(dsn: str) -> list[dict[str, Any]]:
    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    load_users = [u for u in eval_doc["users"] if u["role"] == "load"]
    out = []
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        for u in load_users:
            prov = EvalTokenProvider(user_id=u["id"])
            for attempt in range(6):
                try:
                    tok = prov.get_token()
                    break
                except Exception as exc:
                    if "429" in str(exc) and attempt < 5:
                        time.sleep(15 * (attempt + 1))
                        continue
                    raise
            cur.execute(
                "SELECT id::text FROM public.meetings WHERE user_id = %s AND status = 'completed' ORDER BY created_at DESC LIMIT 1",
                (u["id"],),
            )
            mid = cur.fetchone()[0]
            out.append({"id": u["id"], "email": u["email"], "token": tok, "meeting_id": mid})
            time.sleep(0.15)
    return out


def _first_503_from_csv(csv_path: Path, load_start_epoch: float) -> float | None:
    first_ts = None
    with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
        for row in csv.DictReader(fh):
            if row.get("metric_name") != "http_req_duration":
                continue
            if (row.get("status") or "").strip() == "503":
                ts = float(row["timestamp"])
                if first_ts is None or ts < first_ts:
                    first_ts = ts
    if first_ts is None:
        return None
    return round(max(0.0, first_ts - load_start_epoch), 3)


def _run_one_overload(
    *,
    out_dir: Path,
    mode_label: str,
    k6_mode: str,
    rate: int,
    run_idx: int,
    tokens_payload: list[dict[str, Any]],
    max_recovery_s: int = 600,
) -> dict[str, Any]:
    _restart_backend_clean()

    tag = f"r10_{mode_label}_run{run_idx}"
    csv_path = out_dir / "raw" / f"{tag}.csv"
    sum_path = out_dir / "raw" / f"{tag}_k6_summary.json"
    tmp_tok = out_dir / "raw" / f"_tmp_{tag}_tokens.json"
    tmp_tok.write_text(json.dumps(tokens_payload), encoding="utf-8")

    # Warm user_row_cache for u1 before baseline check
    u1_tok = tokens_payload[0]["token"]
    with httpx.Client(trust_env=False, timeout=5.0) as c:
        c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {u1_tok}"})

    pre_vus = min(300, max(30, rate * 2))
    max_vus = min(600, max(120, rate * 5))
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["K6_NO_USAGE_REPORT"] = "true"
    env["EVAL_BASE_URL"] = "http://127.0.0.1:8000"
    env["EVAL_RATE"] = str(rate)
    env["EVAL_WARMUP_DURATION"] = "0s"
    env["EVAL_DURATION"] = "30s"
    env["EVAL_PREALLOCATED_VUS"] = str(pre_vus)
    env["EVAL_MAX_VUS"] = str(max_vus)
    env["EVAL_STEP_LABEL"] = tag
    env["EVAL_MODE"] = k6_mode
    env["EVAL_TIMEOUT"] = "15s"
    env["EVAL_TOKENS_FILE"] = str(tmp_tok.resolve())

    stop_event = threading.Event()
    load_active_flag = {"active": True}
    health_samples: list[dict[str, Any]] = []
    pool_samples: list[dict[str, Any]] = []
    userme_samples: list[dict[str, Any]] = []
    docker_samples: list[dict[str, Any]] = []

    t_start_pc = time.perf_counter()
    load_start_epoch = time.time()
    load_end_pc = {"t": None}

    def _poll_health():
        with httpx.Client(trust_env=False, timeout=2.0) as c:
            while not stop_event.is_set():
                t0 = time.perf_counter()
                rel_t = round(t0 - t_start_pc, 2)
                st = 0
                err = None
                try:
                    r = c.get("http://127.0.0.1:8000/health")
                    st = r.status_code
                except Exception as exc:
                    err = type(exc).__name__
                dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                health_samples.append({
                    "t_s": rel_t,
                    "phase": "overload" if load_active_flag["active"] else "recovery",
                    "status": st,
                    "latency_ms": dt_ms,
                    "error": err,
                })
                stop_event.wait(max(0.05, 1.0 - (time.perf_counter() - t0)))

    def _poll_pool():
        with httpx.Client(trust_env=False, timeout=2.0) as c:
            while not stop_event.is_set():
                t0 = time.perf_counter()
                rel_t = round(t0 - t_start_pc, 2)
                payload = None
                err = None
                try:
                    r = c.get("http://127.0.0.1:8000/debug/db-pool")
                    if r.status_code == 200:
                        payload = r.json()
                    else:
                        err = f"HTTP_{r.status_code}"
                except Exception as exc:
                    err = type(exc).__name__
                pool_samples.append({
                    "t_s": rel_t,
                    "phase": "overload" if load_active_flag["active"] else "recovery",
                    "pool": payload,
                    "error": err,
                })
                stop_event.wait(max(0.05, 1.0 - (time.perf_counter() - t0)))

    def _poll_userme():
        with httpx.Client(trust_env=False, timeout=5.0) as c:
            while not stop_event.is_set():
                t0 = time.perf_counter()
                rel_t = round(t0 - t_start_pc, 2)
                st = 0
                err = None
                try:
                    r = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {u1_tok}"})
                    st = r.status_code
                except Exception as exc:
                    err = type(exc).__name__
                dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                userme_samples.append({
                    "t_s": rel_t,
                    "phase": "overload" if load_active_flag["active"] else "recovery",
                    "status": st,
                    "latency_ms": dt_ms,
                    "error": err,
                })
                stop_event.wait(max(0.1, 5.0 - (time.perf_counter() - t0)))

    def _poll_docker():
        while not stop_event.is_set():
            t0 = time.perf_counter()
            try:
                p = subprocess.run(
                    ["docker", "stats", "--no-stream", "--format", "{{json .}}", "meeting-recorder-bot-backend-1"],
                    capture_output=True, text=True, timeout=4,
                )
                if p.returncode == 0 and p.stdout.strip():
                    obj = json.loads(p.stdout.strip().splitlines()[0])
                    docker_samples.append({
                        "t_s": round(t0 - t_start_pc, 2),
                        "cpu": obj.get("CPUPerc"),
                        "mem": obj.get("MemUsage"),
                    })
            except Exception:
                pass
            stop_event.wait(max(0.2, 2.0 - (time.perf_counter() - t0)))

    threads = [
        threading.Thread(target=_poll_health, daemon=True),
        threading.Thread(target=_poll_pool, daemon=True),
        threading.Thread(target=_poll_userme, daemon=True),
        threading.Thread(target=_poll_docker, daemon=True),
    ]
    for t in threads:
        t.start()

    try:
        proc = subprocess.run(
            [K6_BIN, "run", "--quiet", "--out", f"csv={csv_path}", "--summary-export", str(sum_path), str(K6_STEP_JS)],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=90,
        )
        k6_rc = proc.returncode
    finally:
        if tmp_tok.exists():
            tmp_tok.unlink()

    load_active_flag["active"] = False
    load_end_t = round(time.perf_counter() - t_start_pc, 2)
    load_end_pc["t"] = load_end_t

    # Observe recovery for up to max_recovery_s (600s); stop early only if BOTH health (5x <= 1s) & /users/me (3x <= 250ms) recover cleanly
    health_rec_t = None
    userme_rec_t = None
    rec_start = time.monotonic()
    while time.monotonic() - rec_start < max_recovery_s:
        rec_h = [x for x in health_samples if x["phase"] == "recovery"]
        if health_rec_t is None and len(rec_h) >= 5:
            # Check trailing 5 consecutive 200 <= 1000ms
            for idx in range(len(rec_h) - 4):
                win = rec_h[idx:idx + 5]
                if all(w["status"] == 200 and w["latency_ms"] <= 1000.0 for w in win):
                    health_rec_t = round(win[-1]["t_s"] - load_end_t, 2)
                    break
        rec_u = [x for x in userme_samples if x["phase"] == "recovery"]
        if userme_rec_t is None and len(rec_u) >= 3:
            for idx in range(len(rec_u) - 2):
                win = rec_u[idx:idx + 3]
                if all(w["status"] == 200 and w["latency_ms"] <= 250.0 for w in win):
                    userme_rec_t = round(win[-1]["t_s"] - load_end_t, 2)
                    break
        if health_rec_t is not None and userme_rec_t is not None:
            # Capture 10s extra post-recovery tail, then stop
            time.sleep(10.0)
            break
        time.sleep(1.0)

    stop_event.set()
    for t in threads:
        t.join(timeout=4.0)

    parsed = parse_k6_csv(csv_path, phase_filter="measure")
    first_503_k6 = _first_503_from_csv(csv_path, load_start_epoch)
    during_health = [x for x in health_samples if x["phase"] == "overload"]
    health_answered_during = any(x["status"] == 200 for x in during_health)
    health_failed_during = any(x["status"] != 200 for x in during_health)

    max_pool_wait = max(
        (x["pool"]["waiting"] for x in pool_samples if x.get("pool")), default=None
    )
    max_pool_use = max(
        (x["pool"]["connections_in_use"] for x in pool_samples if x.get("pool")), default=None
    )

    return {
        "tag": tag,
        "mode": mode_label,
        "target_rps": rate,
        "run_idx": run_idx,
        "load_duration_actual_s": load_end_t,
        "k6_exit_code": k6_rc,
        "k6_summary": parsed,
        "first_503_offset_s": first_503_k6,
        "health_answered_during_overload": health_answered_during,
        "health_timed_out_or_failed_during_overload": health_failed_during,
        "health_recovery_seconds_after_load": health_rec_t,
        "userme_recovery_seconds_after_load": userme_rec_t,
        "recovered_within_60s": bool(health_rec_t is not None and health_rec_t <= 60.0 and userme_rec_t is not None and userme_rec_t <= 60.0),
        "recovered_within_600s": bool(health_rec_t is not None and userme_rec_t is not None),
        "pool_in_use_max": max_pool_use,
        "pool_waiting_max": max_pool_wait,
        "health_samples": health_samples,
        "pool_samples": pool_samples,
        "userme_samples": userme_samples,
        "docker_samples": docker_samples,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 3 Step 3 (R-10) overload & recovery experiments.")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--max-recovery-s", type=int, default=600)
    args = parser.parse_args()
    out_dir = Path(args.out_dir)

    dsn = get_postgres_dsn()
    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)

    tokens = _mint_load_tokens(dsn)
    all_runs = []

    try:
        for mode_label, k6_mode, rate in [
            ("users_me_100", "users_me", 100),
            ("mix_40", "mix", 40),
        ]:
            for r_idx in range(1, 4):
                res = _run_one_overload(
                    out_dir=out_dir,
                    mode_label=mode_label,
                    k6_mode=k6_mode,
                    rate=rate,
                    run_idx=r_idx,
                    tokens_payload=tokens,
                    max_recovery_s=args.max_recovery_s,
                )
                all_runs.append(res)
                # Save incremental progress after each run
                save_json(out_dir / "step3_r10_overload.json", {
                    "metric_id": "R-10",
                    "environment": "ENV-LOCAL: Windows 11, Docker Desktop, remote Supabase",
                    "runs": all_runs,
                })
    finally:
        _restart_backend_clean()

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)

    final_doc = {
        "metric_id": "R-10",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "environment": "ENV-LOCAL: Windows 11, Docker Desktop, remote Supabase",
        "runs": all_runs,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step3_r10_overload.json", final_doc)

    prog_path = out_dir / "phase3_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step3_r10_overload"] = {"status": "done", "updated_at_utc": final_doc["timestamp_utc"]}
    save_json(prog_path, prog)

    print(json.dumps({
        "status": "DONE",
        "summary": [
            {
                "tag": r["tag"],
                "503s": r["k6_summary"]["status_counts"].get("503", 0),
                "first_503_s": r["first_503_offset_s"],
                "health_rec_s": r["health_recovery_seconds_after_load"],
                "userme_rec_s": r["userme_recovery_seconds_after_load"],
                "recovered_60s": r["recovered_within_60s"],
            }
            for r in all_runs
        ],
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
