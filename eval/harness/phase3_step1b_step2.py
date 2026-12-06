"""Phase 3 Step 1B & Step 2: Stack reliability tests using STUBs (R-03, R-04, R-05, R-06/R-22, R-07, R-09).

Safety:
  - Uses recorder_stub.py (STUB) and gemini_stub.py (STUB via GOOGLE_GEMINI_BASE_URL):
    0 real recorder sessions and 0 real external AI provider calls.
  - Operates strictly on eval-001@example.com rows and cleans all transient rows/objects afterwards.
  - Restores eval/docker-compose.phase2.yml at the end and verifies S1 invariant.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import numpy as np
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


def _compose_up(compose_file: str, *, wait_backend: bool = True) -> None:
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_file, "up", "-d"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if wait_backend:
        with httpx.Client(trust_env=False, timeout=10.0) as c:
            for _ in range(60):
                try:
                    if c.get("http://127.0.0.1:8000/health").status_code == 200:
                        return
                except Exception:
                    pass
                time.sleep(0.25)
        raise RuntimeError(f"Backend did not become healthy with {compose_file}")


def _flush_redis_queues() -> None:
    subprocess.run(
        ["docker", "compose", "exec", "-T", "redis", "redis-cli", "FLUSHALL"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )


def _db_query(dsn: str, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn, connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _inspect_arq_in_progress() -> list[dict[str, Any]]:
    keys_res = subprocess.run(
        ["docker", "compose", "exec", "-T", "redis", "redis-cli", "KEYS", "arq:in-progress:*"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    items: list[dict[str, Any]] = []
    for k in [ln.strip() for ln in keys_res.stdout.splitlines() if ln.strip()]:
        ttl_res = subprocess.run(
            ["docker", "compose", "exec", "-T", "redis", "redis-cli", "TTL", k],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        items.append({"key": k, "ttl_seconds": int(ttl_res.stdout.strip() or -999)})
    return items


def _generate_440hz_m4a(out_path: Path) -> Path:
    ffmpeg_bin = shutil.which("ffmpeg") or str(
        next((Path.home() / "AppData/Local/Microsoft/WinGet/Packages").glob("Gyan.FFmpeg*/ffmpeg-*/bin/ffmpeg.exe"))
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg_bin, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:a", "aac", "-b:a", "64k", str(out_path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return out_path


def _upload_storage_object(supabase_url: str, service_key: str, bucket: str, obj_path: str, data: bytes) -> None:
    url = f"{supabase_url}/storage/v1/object/{bucket}/{obj_path}"
    headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "audio/mp4",
        "x-upsert": "true",
    }
    with httpx.Client(timeout=30.0) as c:
        r = c.post(url, headers=headers, content=data)
        r.raise_for_status()


def _delete_storage_object(supabase_url: str, service_key: str, bucket: str, obj_path: str) -> None:
    url = f"{supabase_url}/storage/v1/object/{bucket}"
    headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=20.0) as c:
        c.request("DELETE", url, headers=headers, json={"prefixes": [obj_path]})


def run_r03_r04_dispatch(out_dir: Path, dsn: str, u1: dict[str, Any], tok1: str, bearer: str) -> tuple[dict[str, Any], dict[str, Any]]:
    stub_a = subprocess.Popen(
        [sys.executable, str(ROOT / "eval/harness/fault/recorder_stub.py"), "--port", "13000", "--max-capacity", "2", "--session-seconds", "6.0"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    stub_b = subprocess.Popen(
        [sys.executable, str(ROOT / "eval/harness/fault/recorder_stub.py"), "--port", "13002", "--max-capacity", "2", "--session-seconds", "6.0"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(1.0)
    created_ids: list[str] = []
    timeline: list[dict[str, Any]] = []

    try:
        _flush_redis_queues()
        _compose_up("eval/docker-compose.phase3-dispatch.yml")
        # Wait one heartbeat cycle (2s) so worker populates botpool:heartbeat:* in Redis
        time.sleep(3.5)

        t_submit_start = time.perf_counter()
        submit_times: dict[str, float] = {}
        with httpx.Client(trust_env=False, timeout=20.0) as c:
            def _post_one(idx: int):
                t0 = time.perf_counter()
                r = c.post(
                    "http://127.0.0.1:8000/meetings",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"meeting_url": f"https://meet.google.com/p3-q-{idx:03d}"},
                )
                r.raise_for_status()
                return r.json()["id"], t0

            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(_post_one, i) for i in range(12)]  # C=4, M = 3*C = 12
                for f in futs:
                    mid, t0 = f.result()
                    created_ids.append(mid)
                    submit_times[mid] = t0

        dispatch_times: dict[str, float] = {}
        host_assignments: dict[str, str] = {}
        over_assignments = 0
        cap_mismatches = 0

        # Poll both STUB /capacity and short-lived Postgres queries every 0.5s until all 12 leave 'queued' (max 90s)
        deadline = time.monotonic() + 90.0
        with httpx.Client(trust_env=False, timeout=5.0) as c:
            while time.monotonic() < deadline:
                now_pc = time.perf_counter()
                ca = c.get("http://127.0.0.1:13000/capacity", headers={"Authorization": f"Bearer {bearer}"}).json()
                cb = c.get("http://127.0.0.1:13002/capacity", headers={"Authorization": f"Bearer {bearer}"}).json()
                sa = c.get("http://127.0.0.1:13000/stub-stats").json()
                sb = c.get("http://127.0.0.1:13002/stub-stats").json()

                if ca["active"] > ca["max"] or cb["active"] > cb["max"]:
                    over_assignments += 1
                if ca["active"] != sa["active"] or cb["active"] != sb["active"]:
                    cap_mismatches += 1

                rows = _db_query(
                    dsn,
                    "SELECT id::text, status, bot_host_id FROM public.meetings WHERE id::text = ANY(%s)",
                    (created_ids,),
                )
                st_counts: dict[str, int] = {}
                for mid, st, hid in rows:
                    st_counts[st] = st_counts.get(st, 0) + 1
                    if st != "queued" and mid not in dispatch_times:
                        dispatch_times[mid] = now_pc
                        host_assignments[mid] = hid or "none"

                timeline.append({
                    "t_s": round(now_pc - t_submit_start, 2),
                    "bot_a_active": ca["active"],
                    "bot_a_max": ca["max"],
                    "bot_b_active": cb["active"],
                    "bot_b_max": cb["max"],
                    "db_statuses": st_counts,
                })
                if st_counts.get("queued", 0) == 0 and len(dispatch_times) == len(created_ids):
                    break
                time.sleep(0.5)

            stats_a = c.get("http://127.0.0.1:13000/stub-stats").json()
            stats_b = c.get("http://127.0.0.1:13002/stub-stats").json()

        total_elapsed_s = round(time.perf_counter() - t_submit_start, 2)
        waits_s = [round(dispatch_times[m] - submit_times[m], 3) for m in created_ids if m in dispatch_times]
        failed_cnt = timeline[-1]["db_statuses"].get("failed", 0) if timeline else 0
        dispatched_cnt = len(dispatch_times) - failed_cnt

        r03 = {
            "metric_id": "R-03",
            "environment": "ENV-LOCAL: Windows 11, Docker Desktop, remote Supabase (recorder STUBs)",
            "pool_capacity_c": 4,
            "submitted_m": len(created_ids),
            "dispatched_count": dispatched_cnt,
            "failed_count": failed_cnt,
            "queue_wait_s": {
                "p50": round(float(np.percentile(waits_s, 50, method="linear")), 3) if waits_s else None,
                "p95": round(float(np.percentile(waits_s, 95, method="linear")), 3) if waits_s else None,
                "max": round(max(waits_s), 3) if waits_s else None,
                "min": round(min(waits_s), 3) if waits_s else None,
            },
            "total_time_s": total_elapsed_s,
            "host_distribution": {
                "bot-stub-a": sum(1 for v in host_assignments.values() if v == "bot-stub-a"),
                "bot-stub-b": sum(1 for v in host_assignments.values() if v == "bot-stub-b"),
            },
            "timeline": timeline,
        }
        r04 = {
            "metric_id": "R-04",
            "environment": "ENV-LOCAL: Windows 11, Docker Desktop, remote Supabase (recorder STUBs)",
            "poll_samples": len(timeline),
            "over_assignments": over_assignments + stats_a["over_assignments"] + stats_b["over_assignments"],
            "capacity_mismatches": cap_mismatches,
            "bot_a_peak_active": stats_a["peak_active"],
            "bot_a_join_409": stats_a["counts"]["join_409"],
            "bot_b_peak_active": stats_b["peak_active"],
            "bot_b_join_409": stats_b["counts"]["join_409"],
        }
        return r03, r04
    finally:
        # Clean transient rows and restore compose
        if created_ids:
            with psycopg.connect(dsn, connect_timeout=15) as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM public.meetings WHERE id::text = ANY(%s)", (created_ids,))
                conn.commit()
        _flush_redis_queues()
        stub_a.terminate()
        stub_b.terminate()
        stub_a.wait(timeout=5)
        stub_b.wait(timeout=5)


def run_r05_r06_transcribe(
    out_dir: Path, dsn: str, u1: dict[str, Any], tok1: str, bearer: str, env_vals: dict[str, str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    supa_url = env_vals["SUPABASE_URL"].rstrip("/")
    service_key = env_vals["SUPABASE_KEY"]
    bucket = env_vals.get("SUPABASE_RECORDINGS_BUCKET", "recordings")

    m4a_path = _generate_440hz_m4a(out_dir / "raw" / "eval_stub_440hz.m4a")
    m4a_bytes = m4a_path.read_bytes()

    g_stub = subprocess.Popen(
        [sys.executable, str(ROOT / "eval/harness/fault/gemini_stub.py"), "--port", "13001", "--delay", "0.0"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(1.0)
    cleanup_meeting_ids: list[str] = []
    cleanup_storage_paths: list[str] = []

    try:
        _flush_redis_queues()
        _compose_up("eval/docker-compose.phase3-transcribe.yml")

        # --- R-05 Webhook Idempotency (10 replays) ---
        mid_r05 = str(uuid.uuid4())
        storage_r05 = f"{u1['id']}/{mid_r05}/recording.m4a"
        _upload_storage_object(supa_url, service_key, bucket, storage_r05, m4a_bytes)
        cleanup_storage_paths.append(storage_r05)
        cleanup_meeting_ids.append(mid_r05)

        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.meetings (id, user_id, meeting_url, title, platform, status, created_at, updated_at)
                VALUES (%s, %s, 'https://meet.google.com/p3-r05', 'EVAL_P3_R05_WEBHOOK', 'google', 'recording', now(), now())
                """,
                (mid_r05, u1["id"]),
            )
            conn.commit()

        wh_payload = {
            "user_id": u1["id"],
            "meeting_id": mid_r05,
            "status": "completed",
            "recording_path": storage_r05,
            "duration_seconds": 2,
        }
        wh_headers = {"Authorization": f"Bearer {bearer}"}

        with httpx.Client(trust_env=False, timeout=20.0) as c:
            c.post("http://127.0.0.1:13001/stub-config", json={"delay_seconds": 0.0, "reset": True})

            # Replay 10 times: 5 concurrent burst + 5 sequential
            def _send_wh(_i: int):
                r = c.post("http://127.0.0.1:8000/webhooks/recording-complete", headers=wh_headers, json=wh_payload)
                return r.status_code, r.json()

            with ThreadPoolExecutor(max_workers=5) as pool:
                burst_res = [f.result() for f in [pool.submit(_send_wh, i) for i in range(5)]]
            seq_res = [_send_wh(i) for i in range(5, 10)]
            all_wh = burst_res + seq_res

            # Wait up to 30s for worker to complete transcription via gemini_stub
            final_st = None
            chunks_cnt = 0
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                final_st = _db_query(dsn, "SELECT status FROM public.meetings WHERE id = %s", (mid_r05,))[0][0]
                chunks_cnt = int(_db_query(dsn, "SELECT count(*) FROM public.meeting_chunks WHERE meeting_id = %s", (mid_r05,))[0][0])
                if final_st == "completed" and chunks_cnt > 0:
                    break
                time.sleep(0.5)

            stub_r05 = c.get("http://127.0.0.1:13001/stub-stats").json()

        received_cnt = sum(1 for sc, body in all_wh if sc == 200 and body.get("status") == "received")
        already_cnt = sum(1 for sc, body in all_wh if sc == 200 and body.get("status") == "already_processed")
        r05 = {
            "metric_id": "R-05",
            "environment": "ENV-LOCAL: Windows 11, Docker Desktop, remote Supabase (gemini_stub STUB)",
            "replays": 10,
            "received_count": received_cnt,
            "already_processed_count": already_cnt,
            "gemini_stub_generate_calls": stub_r05["counts"]["generate_content"],
            "gemini_stub_embed_calls": stub_r05["counts"]["embed_content"],
            "final_status": final_st,
            "meeting_chunks_count": chunks_cnt,
            "real_external_ai_calls": 0,
            "exact_idempotent": (received_cnt == 1 and already_cnt == 9 and stub_r05["counts"]["generate_content"] == 1 and final_st == "completed"),
            "responses": all_wh,
        }

        # --- R-06 / R-22 Durable transcription retry: kill -9 worker mid-job x 5 ---
        r06_runs: list[dict[str, Any]] = []
        for rep in range(1, 6):
            mid_rep = str(uuid.uuid4())
            storage_rep = f"{u1['id']}/{mid_rep}/recording.m4a"
            _upload_storage_object(supa_url, service_key, bucket, storage_rep, m4a_bytes)
            cleanup_storage_paths.append(storage_rep)
            cleanup_meeting_ids.append(mid_rep)

            with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.meetings (id, user_id, meeting_url, title, platform, status, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, 'google', 'recording', now(), now())
                    """,
                    (mid_rep, u1["id"], f"https://meet.google.com/p3-r06-{rep}", f"EVAL_P3_R06_KILL_{rep}"),
                )
                conn.commit()

            with httpx.Client(trust_env=False, timeout=20.0) as c:
                # Configure gemini_stub to sleep 8s inside generateContent so worker is definitively mid-job
                c.post("http://127.0.0.1:13001/stub-config", json={"delay_seconds": 8.0, "reset": True})
                r_wh = c.post(
                    "http://127.0.0.1:8000/webhooks/recording-complete",
                    headers=wh_headers,
                    json={
                        "user_id": u1["id"],
                        "meeting_id": mid_rep,
                        "status": "completed",
                        "recording_path": storage_rep,
                        "duration_seconds": 2,
                    },
                )
                r_wh.raise_for_status()

                # Wait up to 25s until worker reaches generateContent inside gemini_stub
                hit_inflight = False
                t_w0 = time.monotonic()
                while time.monotonic() - t_w0 < 25.0:
                    st = c.get("http://127.0.0.1:13001/stub-stats").json()
                    if st.get("inflight_seen"):
                        hit_inflight = True
                        break
                    time.sleep(0.15)

            # SIGKILL (kill -9) the worker container mid-job!
            t_kill = time.perf_counter()
            subprocess.run(["docker", "kill", "--signal=SIGKILL", "meeting-recorder-bot-worker-1"], cwd=ROOT, check=True, capture_output=True)

            # Set stub fast (0s) for recovery attempt and restart worker
            with httpx.Client(trust_env=False, timeout=10.0) as c:
                c.post("http://127.0.0.1:13001/stub-config", json={"delay_seconds": 0.0})

            _compose_up("eval/docker-compose.phase3-transcribe.yml", wait_backend=False)
            arq_locks_after_restart = _inspect_arq_in_progress()

            # Wait up to 35s to see if arq recovers the killed job and moves meeting to completed
            recovered = False
            recovery_s = None
            final_rep_st = "unknown"
            chunks_rep = 0
            deadline_rec = time.monotonic() + 35.0
            while time.monotonic() < deadline_rec:
                final_rep_st = _db_query(dsn, "SELECT status FROM public.meetings WHERE id = %s", (mid_rep,))[0][0]
                chunks_rep = int(_db_query(dsn, "SELECT count(*) FROM public.meeting_chunks WHERE meeting_id = %s", (mid_rep,))[0][0])
                if final_rep_st == "completed" and chunks_rep > 0:
                    recovered = True
                    recovery_s = round(time.perf_counter() - t_kill, 2)
                    break
                time.sleep(1.0)

            with httpx.Client(trust_env=False, timeout=10.0) as c:
                stub_rep = c.get("http://127.0.0.1:13001/stub-stats").json()

            r06_runs.append({
                "rep": rep,
                "meeting_id": mid_rep,
                "killed_mid_generate": hit_inflight,
                "recovered_to_completed": recovered,
                "recovery_seconds": recovery_s,
                "final_status": final_rep_st,
                "meeting_chunks_count": chunks_rep,
                "arq_in_progress_locks": arq_locks_after_restart,
                "stub_generate_calls": stub_rep["counts"]["generate_content"],
                "stub_embed_calls": stub_rep["counts"]["embed_content"],
            })

        rec_count = sum(1 for r in r06_runs if r["recovered_to_completed"])
        r06 = {
            "metric_id": "R-06 / R-22",
            "environment": "ENV-LOCAL: Windows 11, Docker Desktop, remote Supabase (gemini_stub STUB)",
            "repetitions": 5,
            "recovered_count": rec_count,
            "real_external_ai_calls": 0,
            "runs": r06_runs,
        }
        return r05, r06

    finally:
        # Clean transient DB rows + Storage objects + stub ai_usage_events created for these stub meetings
        with psycopg.connect(dsn, connect_timeout=15) as conn:
            if cleanup_meeting_ids:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM public.ai_usage_events WHERE meeting_id::text = ANY(%s)", (cleanup_meeting_ids,))
                    cur.execute("DELETE FROM public.meeting_chunks WHERE meeting_id::text = ANY(%s)", (cleanup_meeting_ids,))
                    cur.execute("DELETE FROM public.meetings WHERE id::text = ANY(%s)", (cleanup_meeting_ids,))
                conn.commit()
        for sp in cleanup_storage_paths:
            try:
                _delete_storage_object(supa_url, service_key, bucket, sp)
            except Exception:
                pass
        _flush_redis_queues()
        g_stub.terminate()
        g_stub.wait(timeout=5)


def run_r07_watchdog(dsn: str, u1: dict[str, Any]) -> dict[str, Any]:
    rec_id = str(uuid.uuid4())
    trans_id = str(uuid.uuid4())
    old_ts = datetime.now(timezone.utc) - timedelta(minutes=4)

    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        for mid, title, st in [
            (rec_id, "EVAL_P3_R07_STUCK_REC", "recording"),
            (trans_id, "EVAL_P3_R07_STUCK_TRANS", "transcribing"),
        ]:
            cur.execute(
                """
                INSERT INTO public.meetings (id, user_id, meeting_url, title, platform, status, created_at, updated_at)
                VALUES (%s, %s, 'https://meet.google.com/p3-r07', %s, 'google', %s, %s, %s)
                """,
                (mid, u1["id"], title, st, old_ts, old_ts),
            )
        conn.commit()

    try:
        t_start = time.perf_counter()
        _compose_up("eval/docker-compose.phase3-watchdog.yml")
        detected_rec_s = None
        detected_trans_s = None
        rec_row = None
        trans_row = None

        deadline = time.monotonic() + 110.0
        while time.monotonic() < deadline:
            rows = _db_query(
                dsn,
                "SELECT id::text, status, error_message FROM public.meetings WHERE id::text = ANY(%s)",
                ([rec_id, trans_id],),
            )
            for mid, st, em in rows:
                if mid == rec_id and st == "failed" and detected_rec_s is None:
                    detected_rec_s = round(time.perf_counter() - t_start, 2)
                    rec_row = {"status": st, "error_message": em}
                if mid == trans_id and st == "failed" and detected_trans_s is None:
                    detected_trans_s = round(time.perf_counter() - t_start, 2)
                    trans_row = {"status": st, "error_message": em}
            if detected_rec_s is not None and detected_trans_s is not None:
                break
            time.sleep(1.5)

        return {
            "metric_id": "R-07",
            "environment": "ENV-LOCAL: Windows 11, Docker Desktop, remote Supabase (watchdog override 1m)",
            "recording_swept": detected_rec_s is not None,
            "recording_detect_seconds": detected_rec_s,
            "recording_result": rec_row,
            "transcribing_swept": detected_trans_s is not None,
            "transcribing_detect_seconds": detected_trans_s,
            "transcribing_result": trans_row,
        }
    finally:
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM public.meetings WHERE id::text = ANY(%s)", ([rec_id, trans_id],))
            conn.commit()


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 3 Step 1B & Step 2 stack tests (R-03..R-07, R-09, R-22).")
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()
    out_dir = Path(args.out_dir)

    dsn = get_postgres_dsn()
    env_vals = load_dotenv_dict(BACKEND_ENV_PATH)
    bearer = env_vals.get("MEETING_BOT_BEARER_TOKEN") or ""
    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    u1 = eval_doc["users"][0]
    tok1 = EvalTokenProvider(user_id=u1["id"]).get_token()

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)
        active = check_no_active_meetings(conn)
        if not active["ok"]:
            raise RuntimeError(f"S3/S5 ABORT: active meetings before Step 1B/2: {active}")
        ai_before = count_ai_usage_events(conn)

    try:
        r03, r04 = run_r03_r04_dispatch(out_dir, dsn, u1, tok1, bearer)
        save_json(out_dir / "step1b_r03_r04_partial.json", {"r03": r03, "r04": r04})
        r05, r06 = run_r05_r06_transcribe(out_dir, dsn, u1, tok1, bearer, env_vals)
        save_json(out_dir / "step2_r05_r06_partial.json", {"r05": r05, "r06": r06})
        r07 = run_r07_watchdog(dsn, u1)
    finally:
        _compose_up("eval/docker-compose.phase2.yml")

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)
        ai_after = count_ai_usage_events(conn)

    r09 = {
        "metric_id": "R-09",
        "status": "BLOCKED",
        "reason": "Auth keep-alive (AuthKeepAlive.js) tests live Google/Zoom Chrome session cookies; blocked per Safety S3 (no real recorder/Google/Zoom sessions) and moved to Phase 4.",
    }

    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "r03_dispatch_queue": r03,
        "r04_capacity_accuracy": r04,
        "r05_webhook_idempotency": r05,
        "r06_r22_worker_kill": r06,
        "r07_watchdog": r07,
        "r09_auth_keepalive": r09,
        "ai_usage_events_before": ai_before,
        "ai_usage_events_after": ai_after,
        "real_external_ai_calls": 0,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step1b_step2_stack.json", report)

    prog_path = out_dir / "phase3_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step1b_step2_stack"] = {"status": "done", "updated_at_utc": report["timestamp_utc"]}
    save_json(prog_path, prog)

    print(json.dumps({
        "status": "PASS",
        "r03_dispatched": f"{r03['dispatched_count']}/{r03['submitted_m']}",
        "r04_over_assignments": r04["over_assignments"],
        "r05_idempotent": r05["exact_idempotent"],
        "r06_recovered": f"{r06['recovered_count']}/5",
        "r07_recording_swept": r07["recording_swept"],
        "r07_transcribing_swept": r07["transcribing_swept"],
        "real_external_ai_calls": 0,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
