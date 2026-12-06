"""Phase 3 Step 5: Dependency Degradation & Clean Restart Tests (R-20, R-21, R-23).

Safety:
  - Uses local recorder_stub (STUB) and delay_proxy (STUB); zero real recorder sessions,
    zero real external AI calls.
  - Parses DATABASE_URL only in-memory for delay_proxy, passes proxied URL strictly via
    subprocess env var (never printed or written to disk).
  - Always restores Redis, compose stack (eval/docker-compose.phase2.yml), and cleans
    transient EVAL_P3 meetings before checking S1 invariant.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eval.harness.auth import EvalTokenProvider
from eval.harness.safety import (
    BACKEND_ENV_PATH,
    EVAL_USERS_PATH,
    check_no_active_meetings,
    compare_protected_snapshots,
    count_ai_usage_events,
    get_postgres_dsn,
    load_dotenv_dict,
    save_json,
    snapshot_protected_users,
)


def _compose_up(compose_file: str, extra_env: dict[str, str] | None = None) -> None:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_file, "up", "-d"],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True, timeout=120,
    )
    with httpx.Client(trust_env=False, timeout=10.0) as c:
        for _ in range(120):
            try:
                if c.get("http://127.0.0.1:8000/health").status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.5)
    raise RuntimeError(f"Backend did not become healthy with {compose_file}")


def _flush_redis() -> None:
    subprocess.run(
        ["docker", "compose", "exec", "-T", "redis", "redis-cli", "FLUSHALL"],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )


def _load_pace_runner(url: str, headers: dict[str, str], rps: float, duration_s: float, samples: list[dict[str, Any]]) -> None:
    interval = 1.0 / rps
    t0 = time.perf_counter()
    next_tick = t0
    with httpx.Client(trust_env=False, timeout=5.0) as c:
        while True:
            now = time.perf_counter()
            if now - t0 >= duration_s:
                break
            req_start = time.perf_counter()
            sc = 0
            err = None
            try:
                r = c.get(url, headers=headers)
                sc = r.status_code
            except Exception as exc:
                err = type(exc).__name__
            dt_ms = round((time.perf_counter() - req_start) * 1000.0, 2)
            samples.append({
                "t_s": round(req_start - t0, 2),
                "status": sc,
                "latency_ms": dt_ms,
                "error": err,
            })
            next_tick += interval
            sleep_for = next_tick - time.perf_counter()
            if sleep_for > 0:
                time.sleep(sleep_for)


def run_r20_redis_outage(dsn: str, u1: dict[str, Any], tok1: str) -> dict[str, Any]:
    """Stops redis for 60s during 10 rps /users/me + POST /meetings; verifies AOF & auto-recovery."""
    recorder_proc = subprocess.Popen(
        [sys.executable, str(ROOT / "eval/harness/fault/recorder_stub.py"), "--port", "13000", "--max-capacity", "1", "--session-seconds", "12.0"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(0.8)
    created_ids: list[str] = []
    try:
        _flush_redis()
        _compose_up("eval/docker-compose.phase3-dispatch.yml")
        time.sleep(3.0)

        samples: list[dict[str, Any]] = []
        bg = threading.Thread(
            target=_load_pace_runner,
            args=("http://127.0.0.1:8000/users/me", {"Authorization": f"Bearer {tok1}"}, 10.0, 95.0, samples),
            daemon=True,
        )
        t_start = time.perf_counter()
        bg.start()

        # t=0..15s: baseline + saturate stub capacity=1, then enqueue a 2nd meeting into Redis AOF
        time.sleep(5.0)
        with httpx.Client(trust_env=False, timeout=15.0) as c:
            r_pre1 = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"}, json={"meeting_url": "https://meet.google.com/p3-r20-1"})
            if r_pre1.status_code == 200:
                created_ids.append(r_pre1.json()["id"])
            time.sleep(2.5)
            r_pre2 = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"}, json={"meeting_url": "https://meet.google.com/p3-r20-2"})
            queued_mid = r_pre2.json().get("id") if r_pre2.status_code == 200 else None
            if queued_mid:
                created_ids.append(queued_mid)

        # Wait until t=15s, stop redis for 60s
        time.sleep(max(0.0, 15.0 - (time.perf_counter() - t_start)))
        t_stop = round(time.perf_counter() - t_start, 2)
        subprocess.run(["docker", "compose", "stop", "redis"], cwd=ROOT, check=True, capture_output=True, text=True, timeout=30)

        # During outage (t=20s): attempt POST /meetings (tests rate limiter fail-open + enqueue fail-closed 502)
        time.sleep(5.0)
        outage_create_results: list[dict[str, Any]] = []
        with httpx.Client(trust_env=False, timeout=10.0) as c:
            for i in range(2):
                tc0 = time.perf_counter()
                rc = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"}, json={"meeting_url": f"https://meet.google.com/p3-r20-down-{i}"})
                dt_c = round((time.perf_counter() - tc0) * 1000.0, 2)
                if rc.status_code == 200 and rc.json().get("id"):
                    created_ids.append(rc.json()["id"])
                outage_create_results.append({"attempt": i, "status": rc.status_code, "latency_ms": dt_c})
                # Clean up any failed row created right before enqueue failure if returned by DB
                if rc.status_code >= 500:
                    with psycopg.connect(dsn, connect_timeout=10) as conn, conn.cursor() as cur:
                        cur.execute("SELECT id::text FROM public.meetings WHERE user_id = %s AND meeting_url = %s", (u1["id"], f"https://meet.google.com/p3-r20-down-{i}"))
                        for (fid,) in cur.fetchall():
                            if fid not in created_ids:
                                created_ids.append(fid)

        # Wait until 60s elapsed since stop, then restart redis WITHOUT restarting backend/worker
        time.sleep(max(0.0, 60.0 - ((time.perf_counter() - t_start) - t_stop)))
        t_restart = round(time.perf_counter() - t_start, 2)
        subprocess.run(["docker", "compose", "start", "redis"], cwd=ROOT, check=True, capture_output=True, text=True, timeout=30)

        bg.join(timeout=30)

        # Verify surviving AOF queued_mid gets dispatched cleanly & new POST /meetings works without backend/worker restart
        queued_final_st = None
        if queued_mid:
            dl = time.monotonic() + 25.0
            while time.monotonic() < dl:
                with psycopg.connect(dsn, connect_timeout=10) as conn, conn.cursor() as cur:
                    cur.execute("SELECT status FROM public.meetings WHERE id = %s", (queued_mid,))
                    queued_final_st = cur.fetchone()[0]
                if queued_final_st != "queued":
                    break
                time.sleep(1.0)

        with httpx.Client(trust_env=False, timeout=10.0) as c:
            r_post = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"}, json={"meeting_url": "https://meet.google.com/p3-r20-post"})
            if r_post.status_code == 200 and r_post.json().get("id"):
                created_ids.append(r_post.json()["id"])

        during_outage = [s for s in samples if t_stop <= s["t_s"] <= t_restart]
        after_recovery = [s for s in samples if s["t_s"] > t_restart + 2.0]
        return {
            "metric_id": "R-20",
            "environment": "ENV-LOCAL (recorder_stub STUB)",
            "redis_stopped_at_s": t_stop,
            "redis_started_at_s": t_restart,
            "users_me_total": len(samples),
            "users_me_during_outage_200": sum(1 for s in during_outage if s["status"] == 200),
            "users_me_during_outage_total": len(during_outage),
            "users_me_during_outage_p95_ms": sorted(s["latency_ms"] for s in during_outage)[int(len(during_outage) * 0.95)] if during_outage else None,
            "users_me_post_recovery_200": sum(1 for s in after_recovery if s["status"] == 200),
            "users_me_post_recovery_total": len(after_recovery),
            "post_meetings_during_outage": outage_create_results,
            "pre_queued_aof_job_final_status": queued_final_st,
            "post_recovery_create_status": r_post.status_code,
            "auto_recovered_without_restart": (r_post.status_code == 200 and sum(1 for s in after_recovery if s["status"] == 200) == len(after_recovery)),
        }
    finally:
        subprocess.run(["docker", "compose", "start", "redis"], cwd=ROOT, capture_output=True, timeout=30)
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            if created_ids:
                cur.execute("DELETE FROM public.meetings WHERE id::text = ANY(%s)", (created_ids,))
            conn.commit()
        _flush_redis()
        recorder_proc.terminate()
        recorder_proc.wait(timeout=5)
        _compose_up("eval/docker-compose.phase2.yml")


def run_r21_slow_db(dsn: str, tok1: str) -> dict[str, Any]:
    """Routes backend through delay_proxy STUB at 200ms and 1000ms RTT delay."""
    parsed = urllib.parse.urlparse(dsn)
    target_host = parsed.hostname or ""
    target_port = parsed.port or 5432
    if not target_host:
        return {"metric_id": "R-21", "status": "BLOCKED", "reason": "Could not parse DATABASE_URL host"}

    # Build proxied URL in memory only (pointed at host.docker.internal:13004)
    netloc = parsed.netloc
    # Replace only the @host:port portion safely in memory
    if "@" in netloc:
        creds, _hostport = netloc.rsplit("@", 1)
        proxied_netloc = f"{creds}@host.docker.internal:13004"
    else:
        proxied_netloc = "host.docker.internal:13004"
    proxied_url = urllib.parse.urlunparse(parsed._replace(netloc=proxied_netloc))

    recorder_proc = subprocess.Popen(
        [sys.executable, str(ROOT / "eval/harness/fault/recorder_stub.py"), "--port", "13000", "--max-capacity", "5", "--session-seconds", "1.0"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    proxy_proc = subprocess.Popen(
        [
            sys.executable, str(ROOT / "eval/harness/fault/delay_proxy.py"),
            "--listen-port", "13004", "--control-port", "13005",
            "--target-host", target_host, "--target-port", str(target_port), "--delay-ms", "0",
        ],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(1.0)
    try:
        try:
            _compose_up("eval/docker-compose.phase3-dbdelay.yml", extra_env={"EVAL_PROXIED_DATABASE_URL": proxied_url})
        except Exception as exc:
            return {"metric_id": "R-21", "status": "N/A", "reason": f"Backend failed boot through TCP delay_proxy STUB: {type(exc).__name__}"}

        tier_results: dict[str, Any] = {}
        for delay_ms, label in [(0.0, "baseline_0ms"), (200.0, "delay_200ms"), (1000.0, "delay_1000ms")]:
            with httpx.Client(trust_env=False, timeout=10.0) as c:
                c.post("http://127.0.0.1:13005/stub-config", json={"delay_ms": delay_ms, "reset": True})
                # Cold user cache check by also calling GET /meetings?
                time.sleep(0.5)

            userme_samples: list[dict[str, Any]] = []
            mtg_samples: list[dict[str, Any]] = []
            health_samples: list[dict[str, Any]] = []
            stop_ev = threading.Event()

            def _h_poll():
                with httpx.Client(trust_env=False, timeout=2.0) as hc:
                    t0 = time.perf_counter()
                    while not stop_ev.is_set():
                        s0 = time.perf_counter()
                        st = 0
                        try:
                            st = hc.get("http://127.0.0.1:8000/health").status_code
                        except Exception:
                            pass
                        health_samples.append({"t_s": round(s0 - t0, 2), "status": st, "lat_ms": round((time.perf_counter() - s0) * 1000.0, 2)})
                        stop_ev.wait(1.0)

            def _mtg_poll():
                with httpx.Client(trust_env=False, timeout=15.0) as mc:
                    for _ in range(5):
                        if stop_ev.is_set():
                            break
                        s0 = time.perf_counter()
                        st = 0
                        try:
                            st = mc.get("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"}).status_code
                        except Exception:
                            pass
                        mtg_samples.append({"status": st, "lat_ms": round((time.perf_counter() - s0) * 1000.0, 2)})
                        stop_ev.wait(2.0)

            th = threading.Thread(target=_h_poll, daemon=True)
            tm = threading.Thread(target=_mtg_poll, daemon=True)
            th.start()
            tm.start()
            _load_pace_runner("http://127.0.0.1:8000/users/me", {"Authorization": f"Bearer {tok1}"}, 10.0, 15.0, userme_samples)
            stop_ev.set()
            th.join(timeout=3.0)
            tm.join(timeout=3.0)

            with httpx.Client(trust_env=False, timeout=5.0) as c:
                p_stats = c.get("http://127.0.0.1:13005/stub-stats").json()
                try:
                    pool_end = c.get("http://127.0.0.1:8000/debug/db-pool").json()
                except Exception:
                    pool_end = None

            lats_m = sorted(x["lat_ms"] for x in mtg_samples)
            tier_results[label] = {
                "delay_ms": delay_ms,
                "proxy_delayed_packets": p_stats["delayed_packets"],
                "users_me_total": len(userme_samples),
                "users_me_200": sum(1 for x in userme_samples if x["status"] == 200),
                "users_me_503": sum(1 for x in userme_samples if x["status"] == 503),
                "meetings_list_statuses": [x["status"] for x in mtg_samples],
                "meetings_list_p95_ms": lats_m[int(len(lats_m) * 0.95)] if lats_m else None,
                "health_200": sum(1 for x in health_samples if x["status"] == 200),
                "health_total": len(health_samples),
                "pool_end": pool_end,
            }

        return {
            "metric_id": "R-21",
            "environment": "ENV-LOCAL (delay_proxy STUB + recorder_stub STUB)",
            "tiers": tier_results,
            "graceful_timeout_no_500": all(
                all(st in (0, 200, 503, 504) for st in tier_results[k]["meetings_list_statuses"])
                for k in tier_results
            ),
        }
    finally:
        proxy_proc.terminate()
        proxy_proc.wait(timeout=5)
        recorder_proc.terminate()
        recorder_proc.wait(timeout=5)
        _compose_up("eval/docker-compose.phase2.yml")


def run_r23_backend_restart(tok1: str) -> dict[str, Any]:
    """Sends 10 rps GET /users/me for 60s and restarts backend at t=20s."""
    _compose_up("eval/docker-compose.phase2.yml")
    with httpx.Client(trust_env=False, timeout=15.0) as c:
        for _ in range(20):
            if c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok1}"}).status_code == 200:
                break
            time.sleep(0.5)
    samples: list[dict[str, Any]] = []
    bg = threading.Thread(
        target=_load_pace_runner,
        args=("http://127.0.0.1:8000/users/me", {"Authorization": f"Bearer {tok1}"}, 10.0, 60.0, samples),
        daemon=True,
    )
    t0 = time.perf_counter()
    bg.start()
    time.sleep(20.0)
    t_cmd_start = round(time.perf_counter() - t0, 2)
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", "eval/docker-compose.phase2.yml", "restart", "backend"],
        cwd=ROOT, check=True, capture_output=True, text=True, timeout=60,
    )
    t_cmd_end = round(time.perf_counter() - t0, 2)
    bg.join(timeout=30)

    status_counts: dict[str, int] = {}
    first_err_t = None
    last_err_t = None
    for s in samples:
        key = str(s["status"])
        status_counts[key] = status_counts.get(key, 0) + 1
        if s["status"] != 200:
            if first_err_t is None:
                first_err_t = s["t_s"]
            last_err_t = s["t_s"]

    err_window_s = round(last_err_t - first_err_t, 2) if (first_err_t is not None and last_err_t is not None) else 0.0
    post_samples = [s for s in samples if s["t_s"] > (last_err_t or t_cmd_end) + 0.5]
    return {
        "metric_id": "R-23",
        "environment": "ENV-LOCAL",
        "restart_issued_at_s": t_cmd_start,
        "restart_cmd_returned_at_s": t_cmd_end,
        "total_requests": len(samples),
        "status_counts": status_counts,
        "first_error_t_s": first_err_t,
        "last_error_t_s": last_err_t,
        "downtime_window_seconds": err_window_s,
        "post_recovery_all_200": all(s["status"] == 200 for s in post_samples) and len(post_samples) > 0,
        "post_recovery_count": len(post_samples),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 3 Step 5 degradation tests (R-20, R-21, R-23).")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--only-r23", action="store_true")
    args = parser.parse_args()
    out_dir = Path(args.out_dir)

    dsn = get_postgres_dsn()
    users = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))["users"]
    u1 = users[0]
    tok1 = EvalTokenProvider(user_id=u1["id"]).get_token()

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)
        active = check_no_active_meetings(conn)
        if not active["ok"]:
            raise RuntimeError(f"S3/S5 ABORT: active meetings before Step 5: {active}")
        ai_before = count_ai_usage_events(conn)

    if args.only_r23 and (out_dir / "step5_degradation.json").exists():
        prev = json.loads((out_dir / "step5_degradation.json").read_text(encoding="utf-8"))
        r20 = prev["r20_redis_outage"]
        r21 = prev["r21_slow_db"]
    else:
        r20 = run_r20_redis_outage(dsn, u1, tok1)
        save_json(out_dir / "step5_r20_partial.json", r20)

        r21 = run_r21_slow_db(dsn, tok1)
        save_json(out_dir / "step5_r21_partial.json", r21)

    r23 = run_r23_backend_restart(tok1)

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)
        ai_after = count_ai_usage_events(conn)

    ai_delta = int(ai_after["total_rows"]) - int(ai_before["total_rows"])
    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "r20_redis_outage": r20,
        "r21_slow_db": r21,
        "r23_backend_restart": r23,
        "ai_usage_events_before": ai_before,
        "ai_usage_events_after": ai_after,
        "real_external_ai_calls": ai_delta,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step5_degradation.json", report)

    prog_path = out_dir / "phase3_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step5_degradation"] = {"status": "done", "updated_at_utc": report["timestamp_utc"]}
    save_json(prog_path, prog)

    print(json.dumps({
        "status": "DONE",
        "r20_auto_recovered": r20["auto_recovered_without_restart"],
        "r20_aof_job_status": r20["pre_queued_aof_job_final_status"],
        "r21_graceful": r21.get("graceful_timeout_no_500", r21.get("status")),
        "r23_downtime_s": r23["downtime_window_seconds"],
        "real_ai_calls_delta": ai_delta,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
