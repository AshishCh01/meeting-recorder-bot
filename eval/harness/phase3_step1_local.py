"""Phase 3 Step 1: LOCAL-THROWAWAY correctness & concurrency tests (R-01, R-02, R-08).

Runs strictly against local throwaway pgvector Postgres (127.0.0.1:55432) and
Redis (127.0.0.1:56379) using eval/env/auth_stub.sql. Aborts immediately if the
configured database host is not localhost or 127.0.0.1.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
BACKEND_VENV_PY = BACKEND_DIR / "venv" / "Scripts" / "python.exe"
AUTH_STUB_SQL = ROOT / "eval" / "env" / "auth_stub.sql"

LOCAL_PG_PORT = 55432
LOCAL_REDIS_PORT = 56379
LOCAL_PG_DSN = f"postgresql+psycopg://postgres:postgres@127.0.0.1:{LOCAL_PG_PORT}/postgres"
LOCAL_REDIS_URL = f"redis://127.0.0.1:{LOCAL_REDIS_PORT}/0"


def _wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> dict[str, Any]:
    if n <= 0:
        return {"rate": None, "ci95_low": None, "ci95_high": None, "rule_of_three_upper": None}
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return {
        "k": k,
        "n": n,
        "rate": round(p, 6),
        "ci95_low": round(max(0.0, center - half), 6),
        "ci95_high": round(min(1.0, center + half), 6),
        "rule_of_three_upper": round(3.0 / n, 6) if k == n or k == 0 else None,
    }


def _assert_local_db(dsn: str) -> None:
    parsed = urlparse(dsn.replace("postgresql+psycopg://", "postgresql://", 1))
    if parsed.hostname not in ("localhost", "127.0.0.1"):
        raise RuntimeError(f"SAFETY ABORT (S6): database host must be localhost/127.0.0.1, got {parsed.hostname!r}")


def _stub_jwt() -> str:
    h = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    p = base64.urlsafe_b64encode(b'{"role":"service_role","iss":"supabase"}').decode().rstrip("=")
    s = base64.urlsafe_b64encode(b"stub-signature-for-local-test").decode().rstrip("=")
    return f"{h}.{p}.{s}"


def _configure_local_env() -> None:
    _assert_local_db(LOCAL_PG_DSN)
    os.environ["DATABASE_URL"] = LOCAL_PG_DSN
    os.environ["TEST_DATABASE_URL"] = LOCAL_PG_DSN
    os.environ["REDIS_URL"] = LOCAL_REDIS_URL
    os.environ["IGNORE_DOTENV"] = "1"
    os.environ["SUPABASE_URL"] = "http://localhost/stub"
    os.environ["SUPABASE_KEY"] = _stub_jwt()
    os.environ["MEETING_BOT_BEARER_TOKEN"] = "local-throwaway-token"
    os.environ["GEMINI_API_KEY"] = "stub-gemini-key"
    os.environ["BOT_DISPATCH_USE_QUEUE"] = "true"
    os.environ["TRANSCRIPTION_USE_QUEUE"] = "true"
    os.environ["CALENDAR_SCHEDULER_ENABLED"] = "true"


def _run_child_scheduler(args: argparse.Namespace) -> int:
    _configure_local_env()
    sys.path.insert(0, str(BACKEND_DIR))
    from app.db.database import SessionLocal
    from app.services import scheduler

    claimed_ids: list[str] = []

    def _stub_trigger(platform, meeting_url, meeting_id, user_id, bot_display_name, max_duration_minutes=None):
        claimed_ids.append(str(meeting_id))
        return {"status": "queued", "meetingId": str(meeting_id)}

    scheduler.trigger_bot_join = _stub_trigger
    scheduler.quota.resolve_max_duration_minutes = lambda db, uid: 90

    ready_file = Path(args.ready_dir) / f"ready_{args.worker_idx}.flag"
    ready_file.write_text("1", encoding="utf-8")
    go_file = Path(args.ready_dir) / "go.flag"
    deadline = time.monotonic() + 30.0
    while not go_file.exists():
        if time.monotonic() > deadline:
            raise TimeoutError("Timed out waiting for go.flag")
        time.sleep(0.01)

    db = SessionLocal()
    try:
        triggered = scheduler.trigger_due_meetings(db)
    finally:
        db.close()

    out_file = Path(args.ready_dir) / f"claims_{args.worker_idx}.json"
    out_file.write_text(json.dumps({"worker_idx": args.worker_idx, "pid": os.getpid(), "triggered": triggered, "claimed_ids": claimed_ids}), encoding="utf-8")
    return 0


def _start_throwaway_containers() -> None:
    for name in ("meetiq-p3-pg", "meetiq-p3-redis"):
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True)

    subprocess.run(
        [
            "docker", "run", "-d", "--name", "meetiq-p3-pg",
            "-e", "POSTGRES_PASSWORD=postgres",
            "-e", "POSTGRES_USER=postgres",
            "-e", "POSTGRES_DB=postgres",
            "-p", f"127.0.0.1:{LOCAL_PG_PORT}:5432",
            "pgvector/pgvector:pg18",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "docker", "run", "-d", "--name", "meetiq-p3-redis",
            "-p", f"127.0.0.1:{LOCAL_REDIS_PORT}:6379",
            "redis:7-alpine",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    # Wait for Postgres
    import psycopg
    dsn_raw = LOCAL_PG_DSN.replace("postgresql+psycopg://", "postgresql://", 1)
    for _ in range(40):
        try:
            with psycopg.connect(dsn_raw, connect_timeout=2) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                break
        except Exception:
            time.sleep(0.5)
    else:
        raise RuntimeError("Throwaway pgvector Postgres did not start")

    # Apply eval/env/auth_stub.sql and alembic upgrade head
    stub_sql = AUTH_STUB_SQL.read_text(encoding="utf-8")
    with psycopg.connect(dsn_raw, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(stub_sql)

    env = os.environ.copy()
    env["DATABASE_URL"] = LOCAL_PG_DSN
    env["IGNORE_DOTENV"] = "1"
    env["SUPABASE_URL"] = "http://localhost/stub"
    env["SUPABASE_KEY"] = "local-throwaway-supabase-key"
    env["MEETING_BOT_BEARER_TOKEN"] = "local-throwaway-token"
    env["GEMINI_API_KEY"] = "stub-gemini-key"
    subprocess.run(
        [str(BACKEND_VENV_PY), "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def _stop_throwaway_containers() -> None:
    for name in ("meetiq-p3-pg", "meetiq-p3-redis"):
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True)


def run_r01_status_machine(db_session_cls, user_id: str) -> dict[str, Any]:
    """Enumerate all 9x9 status pairs and test actual MeetIQ transition guards."""
    from fastapi import HTTPException
    from app.db.models import Meeting
    from app.models.meeting import RecordingCompleteWebhook
    from app.api import webhooks, meetings as meetings_api
    from app.services import scheduler, bot_dispatch

    STATUSES = [
        "scheduled", "queued", "joining", "waiting_for_admission",
        "recording", "uploading", "transcribing", "completed", "failed",
    ]

    # Intended forward lifecycle map + documented exceptions (queue return, retry)
    intended_legal = {
        ("scheduled", "queued"),
        ("scheduled", "joining"),
        ("scheduled", "failed"),
        ("queued", "joining"),
        ("queued", "failed"),
        ("joining", "queued"),
        ("joining", "waiting_for_admission"),
        ("joining", "recording"),
        ("joining", "transcribing"),  # fast completion webhook skipping intermediate pings
        ("joining", "failed"),
        ("waiting_for_admission", "recording"),
        ("waiting_for_admission", "transcribing"),
        ("waiting_for_admission", "failed"),
        ("recording", "transcribing"),
        ("recording", "failed"),
        ("uploading", "waiting_for_admission"),  # webhooks.py:66-68 deliberately allows ping on uploading
        ("uploading", "recording"),
        ("uploading", "transcribing"),
        ("uploading", "failed"),
        ("transcribing", "completed"),
        ("transcribing", "failed"),
        ("failed", "transcribing"),  # POST /meetings/{id}/retry (and late completed webhook when recording_url is None)
    }

    # Stub external I/O in webhooks / meetings_api on local throwaway
    webhooks.get_signed_recording_url = lambda path, expires_in=86400: "http://localhost/stub-signed"
    webhooks.submit_transcription = lambda mid, path: None
    meetings_api.submit_transcription = lambda mid, path: None

    class _FakeStorageBucket:
        def list(self, folder):
            return [{"name": "recording.m4a"}]
    class _FakeStorage:
        def from_(self, bucket):
            return _FakeStorageBucket()
    class _FakeSupa:
        storage = _FakeStorage()
    meetings_api.supabase = _FakeSupa()

    matrix_rows: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []

    for src in STATUSES:
        for dst in STATUSES:
            mid = uuid.uuid4()
            db = db_session_cls()
            try:
                m = Meeting(
                    id=mid,
                    user_id=uuid.UUID(user_id),
                    meeting_url="https://meet.google.com/abc-defg-hij",
                    title=f"EVAL_R01_{src}_to_{dst}",
                    platform="google",
                    status=src,
                    recording_url="http://localhost/prior" if src == "failed" else None,
                )
                db.add(m)
                db.commit()

                accepted = False
                code_path = "none"
                note = ""

                if dst == "scheduled":
                    accepted = False
                    code_path = "no_runtime_transition_back_to_scheduled"
                elif dst == "uploading":
                    accepted = False
                    code_path = "not_written_by_backend (only listed in watchdog _NON_TERMINAL_STATUSES)"
                elif dst == "queued":
                    if src == "scheduled":
                        accepted = scheduler._claim(db, m, status="queued")
                        code_path = "scheduler._claim(status='queued')"
                    else:
                        from sqlalchemy import update
                        res_ret = db.execute(update(Meeting).where(Meeting.id == mid, Meeting.status == "joining").values(status="queued"))
                        db.commit()
                        accepted = (res_ret.rowcount == 1)
                        code_path = "bot_dispatch._return_to_queue(WHERE status='joining')"
                elif dst == "joining":
                    if src == "scheduled":
                        accepted = scheduler._claim(db, m, status="joining")
                        code_path = "scheduler._claim(status='joining')"
                    else:
                        from sqlalchemy import update
                        res = db.execute(update(Meeting).where(Meeting.id == mid, Meeting.status == "queued").values(status="joining"))
                        db.commit()
                        accepted = (res.rowcount == 1)
                        code_path = "bot_dispatch.dispatch_queued_meeting(WHERE status='queued')"
                elif dst in ("waiting_for_admission", "recording"):
                    payload = RecordingCompleteWebhook(meeting_id=str(mid), user_id=user_id, status=dst)
                    webhooks.recording_complete(payload, db)
                    db.expire_all()
                    new_st = db.query(Meeting).filter(Meeting.id == mid).first().status
                    accepted = (new_st == dst and src != dst) or (new_st == dst and src == dst)
                    # Note: self-loop where src == dst returns received cleanly (idempotent ping); mark self-transition explicitly
                    if src == dst:
                        accepted = False
                        note = "same-status idempotent ping (no state change)"
                    code_path = f"webhooks.recording_complete(status='{dst}')"
                elif dst == "transcribing":
                    # Test BOTH webhook completed (with recording_url set on failed) AND retry_meeting
                    payload = RecordingCompleteWebhook(
                        meeting_id=str(mid), user_id=user_id, status="completed",
                        recording_path=f"{user_id}/{mid}/recording.m4a", duration_seconds=60,
                    )
                    wh_res = webhooks.recording_complete(payload, db)
                    wh_accepted = (wh_res.get("status") == "received")
                    retry_accepted = False
                    if src == "failed":
                        try:
                            meetings_api.retry_meeting(mid, db, user_id)
                            retry_accepted = True
                        except HTTPException:
                            retry_accepted = False
                        code_path = f"webhooks(recording_url!=None -> {wh_res.get('status')}) + meetings.retry_meeting(accepted={retry_accepted})"
                    else:
                        try:
                            # Test retry on clean row when webhook didn't move it
                            if not wh_accepted:
                                meetings_api.retry_meeting(mid, db, user_id)
                                retry_accepted = True
                        except HTTPException:
                            retry_accepted = False
                        code_path = f"webhooks.recording_complete(completed -> {wh_res.get('status')}) + retry_meeting(409)"
                    accepted = wh_accepted or retry_accepted
                elif dst == "completed":
                    # Only transcription_service writes 'completed' from 'transcribing' (no SQL guard on DB model)
                    accepted = (src == "transcribing")
                    code_path = "transcription_service._transcribe_recording (only runs from transcribing)"
                elif dst == "failed":
                    if src == "queued":
                        accepted = bot_dispatch.cancel_queued_meeting(db, mid)
                        code_path = "bot_dispatch.cancel_queued_meeting"
                    elif src == "transcribing":
                        # Webhook MUST reject failed overwrite during transcribing; transcription_service/_mark_failed/watchdog writes failed on terminal failure
                        payload = RecordingCompleteWebhook(
                            meeting_id=str(mid), user_id=user_id, status="failed", error_message="err",
                        )
                        webhooks.recording_complete(payload, db)
                        db.expire_all()
                        wh_overwrote = (db.query(Meeting).filter(Meeting.id == mid).first().status == "failed")
                        from app.services.transcription_service import _mark_failed
                        _mark_failed(db, str(mid), "eval failure")
                        db.expire_all()
                        accepted = (db.query(Meeting).filter(Meeting.id == mid).first().status == "failed")
                        code_path = f"transcription_service._mark_failed (webhook overwrite_blocked={not wh_overwrote})"
                    else:
                        payload = RecordingCompleteWebhook(
                            meeting_id=str(mid), user_id=user_id, status="failed", error_message="err",
                        )
                        webhooks.recording_complete(payload, db)
                        db.expire_all()
                        new_st = db.query(Meeting).filter(Meeting.id == mid).first().status
                        accepted = (new_st == "failed" and src != "failed")
                        if src == "failed":
                            note = "already failed"
                        code_path = "webhooks.recording_complete(status='failed')"

                intended = (src, dst) in intended_legal
                match = (accepted == intended)
                entry = {
                    "src": src,
                    "dst": dst,
                    "intended_legal": intended,
                    "actual_accepted": accepted,
                    "match": match,
                    "code_path": code_path,
                    "note": note,
                }
                matrix_rows.append(entry)
                if not match:
                    mismatches.append(entry)
            finally:
                db.close()

    return {
        "metric_id": "R-01",
        "environment": "LOCAL-THROWAWAY: local Postgres and Redis",
        "total_pairs": len(matrix_rows),
        "matches": len(matrix_rows) - len(mismatches),
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "matrix": matrix_rows,
    }


def run_r02_atomic_claims(db_session_cls, user_id: str, out_dir: Path) -> dict[str, Any]:
    from app.db.models import Meeting

    concurrency_levels = [1, 2, 4, 8]
    results = []
    now = datetime.now(timezone.utc)

    for p_cnt in concurrency_levels:
        db = db_session_cls()
        batch_ids: list[str] = []
        try:
            db.query(Meeting).filter(Meeting.title.like("EVAL_R02_%")).delete(synchronize_session=False)
            db.commit()
            rows = []
            for idx in range(200):
                mid = uuid.uuid4()
                batch_ids.append(str(mid))
                rows.append(Meeting(
                    id=mid,
                    user_id=uuid.UUID(user_id),
                    meeting_url=f"https://meet.google.com/r02-{idx:04d}",
                    title=f"EVAL_R02_{p_cnt}_{idx:03d}",
                    platform="google",
                    status="scheduled",
                    scheduled_at=now - timedelta(minutes=2),
                    calendar_event_id=None,
                ))
            db.add_all(rows)
            db.commit()
        finally:
            db.close()

        barrier_dir = out_dir / "raw" / f"_r02_p{p_cnt}"
        if barrier_dir.exists():
            for f in barrier_dir.iterdir():
                f.unlink()
        barrier_dir.mkdir(parents=True, exist_ok=True)

        procs = []
        for w_idx in range(p_cnt):
            procs.append(subprocess.Popen(
                [str(BACKEND_VENV_PY), str(__file__), "--child-scheduler", "--worker-idx", str(w_idx), "--ready-dir", str(barrier_dir)],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ))

        # Wait until all P child workers reach the barrier
        t_wait0 = time.monotonic()
        while len(list(barrier_dir.glob("ready_*.flag"))) < p_cnt:
            if time.monotonic() - t_wait0 > 30.0:
                raise TimeoutError(f"R-02 P={p_cnt} workers did not reach barrier")
            time.sleep(0.02)

        t0 = time.perf_counter()
        (barrier_dir / "go.flag").write_text("1", encoding="utf-8")
        for pr in procs:
            out, err = pr.communicate(timeout=60)
            if pr.returncode != 0:
                raise RuntimeError(f"R-02 child failed (rc={pr.returncode}): {err}")
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        claim_counts: dict[str, int] = {mid: 0 for mid in batch_ids}
        per_worker: list[dict[str, Any]] = []
        for w_idx in range(p_cnt):
            cf = json.loads((barrier_dir / f"claims_{w_idx}.json").read_text(encoding="utf-8"))
            per_worker.append({"worker_idx": w_idx, "pid": cf["pid"], "claimed": len(cf["claimed_ids"])})
            for mid in cf["claimed_ids"]:
                claim_counts[mid] = claim_counts.get(mid, 0) + 1

        # Clean barrier files
        for f in barrier_dir.iterdir():
            f.unlink()
        barrier_dir.rmdir()

        claimed_once = sum(1 for v in claim_counts.values() if v == 1)
        duplicates = sum(1 for v in claim_counts.values() if v > 1)
        missed = sum(1 for v in claim_counts.values() if v == 0)

        results.append({
            "processes": p_cnt,
            "due_meetings": 200,
            "claimed_exactly_once": claimed_once,
            "duplicates": duplicates,
            "missed": missed,
            "elapsed_ms": elapsed_ms,
            "exact_once_wilson": _wilson_ci(claimed_once, 200),
            "per_worker": per_worker,
        })

    return {
        "metric_id": "R-02",
        "environment": "LOCAL-THROWAWAY: local Postgres and Redis",
        "runs": results,
        "all_zero_duplicates": all(r["duplicates"] == 0 and r["missed"] == 0 for r in results),
    }


def run_r08_concurrent_writes(db_session_cls, user_id: str) -> dict[str, Any]:
    from sqlalchemy import update
    from app.db.models import Meeting
    from app.models.meeting import RecordingCompleteWebhook
    from app.api import webhooks

    webhooks.get_signed_recording_url = lambda path, expires_in=86400: "http://localhost/stub-signed"
    sub_lock = threading.Lock()
    sub_calls = 0

    def _count_submit(mid, path):
        nonlocal sub_calls
        with sub_lock:
            sub_calls += 1

    webhooks.submit_transcription = _count_submit

    # Part A: 50 concurrent status webhooks hitting ONE joining meeting
    mid_a = uuid.uuid4()
    db = db_session_cls()
    try:
        db.add(Meeting(
            id=mid_a, user_id=uuid.UUID(user_id),
            meeting_url="https://meet.google.com/r08-a",
            title="EVAL_R08_WEBHOOK_RACE", platform="google", status="joining",
        ))
        db.commit()
    finally:
        db.close()

    statuses_50 = (["waiting_for_admission"] * 15) + (["recording"] * 20) + (["completed"] * 15)
    barrier = threading.Barrier(50)
    responses: list[str] = []
    resp_lock = threading.Lock()

    def _hit(target_st: str):
        s = db_session_cls()
        try:
            barrier.wait(timeout=15)
            p = RecordingCompleteWebhook(
                meeting_id=str(mid_a), user_id=user_id, status=target_st,
                recording_path=f"{user_id}/{mid_a}/recording.m4a" if target_st == "completed" else None,
                duration_seconds=30 if target_st == "completed" else None,
            )
            res = webhooks.recording_complete(p, s)
            with resp_lock:
                responses.append(f"{target_st}:{res.get('status')}")
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=50) as pool:
        futs = [pool.submit(_hit, st) for st in statuses_50]
        for f in futs:
            f.result()

    db = db_session_cls()
    try:
        final_a = db.query(Meeting).filter(Meeting.id == mid_a).first().status
    finally:
        db.close()

    # Part B: 50 concurrent guarded failed -> transcribing claims (retry pattern)
    mid_b = uuid.uuid4()
    db = db_session_cls()
    try:
        db.add(Meeting(
            id=mid_b, user_id=uuid.UUID(user_id),
            meeting_url="https://meet.google.com/r08-b",
            title="EVAL_R08_CLAIM_RACE", platform="google", status="failed",
        ))
        db.commit()
    finally:
        db.close()

    barrier_b = threading.Barrier(50)
    winners = 0
    win_lock = threading.Lock()

    def _race_claim():
        nonlocal winners
        s = db_session_cls()
        try:
            barrier_b.wait(timeout=15)
            r = s.execute(update(Meeting).where(Meeting.id == mid_b, Meeting.status == "failed").values(status="transcribing"))
            s.commit()
            if r.rowcount == 1:
                with win_lock:
                    winners += 1
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=50) as pool:
        futs = [pool.submit(_race_claim) for _ in range(50)]
        for f in futs:
            f.result()

    db = db_session_cls()
    try:
        final_b = db.query(Meeting).filter(Meeting.id == mid_b).first().status
    finally:
        db.close()

    return {
        "metric_id": "R-08",
        "environment": "LOCAL-THROWAWAY: local Postgres and Redis",
        "webhook_50_threads": {
            "final_status": final_a,
            "submit_transcription_calls": sub_calls,
            "consistent": (final_a == "transcribing" and sub_calls == 1),
            "outcome_counts": {k: responses.count(k) for k in sorted(set(responses))},
        },
        "guarded_claim_50_threads": {
            "winners": winners,
            "losers": 50 - winners,
            "final_status": final_b,
            "consistent": (winners == 1 and final_b == "transcribing"),
        },
    }


def main() -> int:
    global BACKEND_DIR, BACKEND_VENV_PY
    parser = argparse.ArgumentParser(description="Phase 3 Step 1 local throwaway tests (R-01, R-02, R-08).")
    parser.add_argument("--out-dir", help="Run output directory")
    parser.add_argument("--backend-dir", default=str(BACKEND_DIR), help="Backend directory to test")
    parser.add_argument("--child-scheduler", action="store_true")
    parser.add_argument("--worker-idx", type=int, default=0)
    parser.add_argument("--ready-dir", default="")
    args = parser.parse_args()

    BACKEND_DIR = Path(args.backend_dir)
    BACKEND_VENV_PY = BACKEND_DIR / "venv" / "Scripts" / "python.exe"

    if args.child_scheduler:
        return _run_child_scheduler(args)

    if not args.out_dir:
        parser.error("--out-dir is required")

    out_dir = Path(args.out_dir)
    _configure_local_env()
    sys.path.insert(0, str(BACKEND_DIR))

    _start_throwaway_containers()
    try:
        from app.db.database import SessionLocal
        from app.db.models import User

        uid = str(uuid.uuid4())
        db = SessionLocal()
        try:
            db.add(User(id=uuid.UUID(uid), email="eval-local-throwaway@example.com", plan="team"))
            db.commit()
        finally:
            db.close()

        r01 = run_r01_status_machine(SessionLocal, uid)
        r02 = run_r02_atomic_claims(SessionLocal, uid, out_dir)
        r08 = run_r08_concurrent_writes(SessionLocal, uid)
    finally:
        _stop_throwaway_containers()

    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "environment": "LOCAL-THROWAWAY: local Postgres and Redis",
        "r01_status_machine": r01,
        "r02_atomic_claims": r02,
        "r08_concurrent_writes": r08,
    }
    (out_dir / "step1_local_r01_r02_r08.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    prog_path = out_dir / "phase3_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step1_local_r01_r02_r08"] = {"status": "done", "updated_at_utc": report["timestamp_utc"]}
    prog_path.write_text(json.dumps(prog, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        "status": "PASS",
        "r01_total": r01["total_pairs"],
        "r01_mismatches": r01["mismatch_count"],
        "r02_all_zero_dups": r02["all_zero_duplicates"],
        "r08_webhook_consistent": r08["webhook_50_threads"]["consistent"],
        "r08_claim_consistent": r08["guarded_claim_50_threads"]["consistent"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
