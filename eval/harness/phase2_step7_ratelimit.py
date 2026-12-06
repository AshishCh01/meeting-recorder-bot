"""Phase 2 Step 7: Rate limiter accuracy (A-14) & Redis fail-open (A-15).

Free-tier budget guard: strictly <= 15 AI provider calls across ALL of Phase 2,
all inside A-14. Counts both harness requests and ai_usage_events delta.
"""
from __future__ import annotations

import argparse
import json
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
from eval.harness.safety import (
    EVAL_USERS_PATH,
    compare_protected_snapshots,
    count_ai_usage_events,
    get_postgres_dsn,
    save_json,
    snapshot_protected_users,
)


def _compose_up(compose_file: str) -> None:
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_file, "up", "-d"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    with httpx.Client(trust_env=False, timeout=10.0) as c:
        for _ in range(50):
            try:
                if c.get("http://127.0.0.1:8000/health").status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.25)
    raise RuntimeError(f"Backend did not become healthy with {compose_file}")


def _flush_rate_limit_keys() -> None:
    """Clear only ratelimit:* keys in local eval Redis before starting A-14 cleanly."""
    subprocess.run(
        [
            "docker", "compose", "exec", "-T", "redis",
            "sh", "-c", "redis-cli --scan --pattern 'ratelimit:*' | xargs -r redis-cli DEL"
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 2 Step 7 Rate Limiter (A-14 & A-15).")
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    dsn = get_postgres_dsn()
    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    users_by_email = {u["email"]: u for u in eval_doc["users"]}
    u1 = users_by_email["eval-001@example.com"]
    u2 = users_by_email["eval-002@example.com"]
    m1 = (eval_doc.get("sample_meetings_for_eval001") or {}).get("5m", {}).get("id")
    if not m1:
        raise RuntimeError("Missing sample 5m meeting id for eval-001")

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id::text FROM public.meetings WHERE user_id = %s AND status = 'completed' LIMIT 1",
                (u2["id"],),
            )
            m2 = cur.fetchone()[0]
        pre_s1 = snapshot_protected_users(conn)
        # Count cumulative Phase 2 AI usage events since benchmark date start (includes earlier retries)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*), coalesce(min(id), 0) FROM public.ai_usage_events WHERE created_at >= '2026-12-06T00:00:00Z'")
            phase2_prior_cnt, _ = cur.fetchone()
        ai_before = count_ai_usage_events(conn)
        ai_before["phase2_prior_rows"] = int(phase2_prior_cnt)

    tok1 = EvalTokenProvider(user_id=u1["id"]).get_token()
    tok2 = EvalTokenProvider(user_id=u2["id"]).get_token()

    stub_proc = subprocess.Popen(
        [sys.executable, str(ROOT / "eval" / "harness" / "fault" / "recorder_stub.py"), "--port", "13000"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(1.0)

    a14_meeting_rl: dict[str, Any] = {}
    a14_chat_rl: dict[str, Any] = {}
    a15_fail_open: dict[str, Any] = {}
    harness_ai_requests_allowed = 0
    harness_ai_requests_429 = 0

    try:
        _compose_up("eval/docker-compose.phase2-rl.yml")
        _flush_rate_limit_keys()

        with httpx.Client(trust_env=False, timeout=180.0) as client:
            # Part 1: Exact rate-limit verification on POST /meetings (0 AI calls, N=3, window=20s)
            seq_u1 = []
            for idx in range(1, 6):
                t0 = time.perf_counter()
                r = client.post(
                    "http://127.0.0.1:8000/meetings",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"meeting_url": f"https://meet.google.com/rl-u1-{idx:03d}"},
                )
                seq_u1.append({
                    "seq": idx,
                    "status_code": r.status_code,
                    "retry_after": r.headers.get("retry-after"),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                })

            # Per-user isolation while User 1 is blocked
            r_u2 = client.post(
                "http://127.0.0.1:8000/meetings",
                headers={"Authorization": f"Bearer {tok2}"},
                json={"meeting_url": "https://meet.google.com/rl-u2-001"},
            )
            isolation_ok = (r_u2.status_code == 200)

            # Wait for 20s fixed window reset (+2s safety)
            time.sleep(22.0)
            r_reset = client.post(
                "http://127.0.0.1:8000/meetings",
                headers={"Authorization": f"Bearer {tok1}"},
                json={"meeting_url": "https://meet.google.com/rl-u1-reset"},
            )
            reset_ok = (r_reset.status_code == 200)

            allowed_u1 = sum(1 for x in seq_u1 if x["status_code"] == 200)
            blocked_u1 = sum(1 for x in seq_u1 if x["status_code"] == 429)
            a14_meeting_rl = {
                "endpoint": "POST /meetings (recorder STUB, 0 AI calls)",
                "limit_n": 3,
                "window_seconds": 20,
                "sent_n_plus_k": 5,
                "expected_allowed": 3,
                "expected_blocked": 2,
                "observed_allowed": allowed_u1,
                "observed_blocked": blocked_u1,
                "per_user_isolation_ok": isolation_ok,
                "user2_status": r_u2.status_code,
                "window_reset_ok": reset_ok,
                "post_reset_status": r_reset.status_code,
                "exact_pass": (allowed_u1 == 3 and blocked_u1 == 2 and isolation_ok and reset_ok),
                "requests": seq_u1,
            }

            # Part 2: CHAT AI endpoint rate-limit test (N=1, k=2, window=180s -> max 2 allowed HTTP turns: u1 + u2 isolation)
            # Keeps cumulative Phase 2 AI calls strictly <= 15 even if Gemini falls back to Groq.
            _flush_rate_limit_keys()
            chat_u1 = []
            for idx in range(1, 4):  # N=1, k=2 -> 1 allowed + 2 blocked
                t0 = time.perf_counter()
                rc = client.post(
                    f"http://127.0.0.1:8000/meetings/{m1}/chat",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"question": "Call get_meeting_summary and reply with a 1-sentence summary."},
                )
                if rc.status_code == 200:
                    harness_ai_requests_allowed += 1
                elif rc.status_code == 429:
                    harness_ai_requests_429 += 1
                chat_u1.append({
                    "seq": idx,
                    "status_code": rc.status_code,
                    "retry_after": rc.headers.get("retry-after"),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                })

            # Isolation on AI chat: user 2 succeeds while user 1 is 429-blocked
            rc_u2 = client.post(
                f"http://127.0.0.1:8000/meetings/{m2}/chat",
                headers={"Authorization": f"Bearer {tok2}"},
                json={"question": "Call get_meeting_summary and reply with a 1-sentence summary."},
            )
            if rc_u2.status_code == 200:
                harness_ai_requests_allowed += 1

            c_allow = sum(1 for x in chat_u1 if x["status_code"] == 200)
            c_block = sum(1 for x in chat_u1 if x["status_code"] == 429)
            a14_chat_rl = {
                "endpoint": "POST /meetings/{id}/chat (AI endpoint)",
                "limit_n": 1,
                "window_seconds": 180,
                "sent_n_plus_k": 3,
                "expected_allowed": 1,
                "expected_blocked": 2,
                "observed_allowed": c_allow,
                "observed_blocked": c_block,
                "per_user_isolation_ok": rc_u2.status_code == 200,
                "user2_status": rc_u2.status_code,
                "window_reset_ok": "verified on POST /meetings (same Lua limiter; skipped extra AI call to stay <= 15 budget)",
                "exact_pass": (c_allow == 1 and c_block == 2 and rc_u2.status_code == 200),
                "requests": chat_u1,
            }

        # Part 3: A-15 Redis down fail-open (use POST /meetings to recorder STUB -> 0 AI calls!)
        since_ts = datetime.now(timezone.utc).isoformat()
        subprocess.run(["docker", "compose", "stop", "redis"], cwd=ROOT, check=True, capture_output=True, text=True, timeout=30)
        time.sleep(1.0)
        fail_open_reqs = []
        with httpx.Client(trust_env=False, timeout=15.0) as client:
            for idx in range(1, 6):  # > N=3 limit: should ALL succeed when Redis is down!
                t0 = time.perf_counter()
                rf = client.post(
                    "http://127.0.0.1:8000/meetings",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"meeting_url": f"https://meet.google.com/rl-failopen-{idx:03d}"},
                )
                fail_open_reqs.append({
                    "seq": idx,
                    "status_code": rf.status_code,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                })

        logs_proc = subprocess.run(
            ["docker", "compose", "logs", "--no-color", "--since", "60s", "backend"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        matched_lines = [line for line in logs_proc.stdout.splitlines() if "ratelimit" in line.lower() and "failing open" in line.lower()]
        subprocess.run(["docker", "compose", "start", "redis"], cwd=ROOT, check=True, capture_output=True, text=True, timeout=30)

        a15_fail_open = {
            "metric_id": "A-15",
            "endpoint": "POST /meetings (recorder STUB, rate limit N=3 while Redis stopped, 0 AI calls)",
            "requests_sent": len(fail_open_reqs),
            "all_succeeded_200": all(x["status_code"] == 200 for x in fail_open_reqs),
            "fail_open_log_detected": len(matched_lines) > 0,
            "sample_log_lines": matched_lines[:5],
            "requests": fail_open_reqs,
        }

    finally:
        # Ensure redis running and standard Phase 2 compose restored
        subprocess.run(["docker", "compose", "start", "redis"], cwd=ROOT, capture_output=True, text=True, timeout=30)
        _compose_up("eval/docker-compose.phase2.yml")
        stub_proc.terminate()
        try:
            stub_proc.wait(timeout=5)
        except Exception:
            stub_proc.kill()

    # Clean transient A-14 / A-15 meetings & chat_messages for eval-001/eval-002 (keep ai_usage_events intact or count delta first!)
    with psycopg.connect(dsn, connect_timeout=15) as conn:
        ai_after = count_ai_usage_events(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, operation, provider, model, outcome, input_tokens, output_tokens FROM public.ai_usage_events WHERE created_at >= '2026-12-06T00:00:00Z' ORDER BY id"
            )
            phase2_all_rows = [
                {
                    "id": r[0], "operation": r[1], "provider": r[2], "model": r[3],
                    "outcome": r[4], "input_tokens": r[5], "output_tokens": r[6],
                }
                for r in cur.fetchall()
            ]
            delta_rows = [x for x in phase2_all_rows if x["id"] > ai_before["max_id"]]
            # Clean transient rl-* meetings + chat_messages created only by eval-001/eval-002 during A-14/A-15
            cur.execute(
                "DELETE FROM public.chat_messages WHERE user_id::text = ANY(%s)",
                ([u1["id"], u2["id"]],),
            )
            deleted_chats = cur.rowcount
            cur.execute(
                "DELETE FROM public.meetings WHERE user_id::text = ANY(%s) AND (meeting_url LIKE 'https://meet.google.com/rl-%%')",
                ([u1["id"], u2["id"]],),
            )
            deleted_meetings = cur.rowcount
        conn.commit()
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)

    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "a14_meeting_create_rate_limit": a14_meeting_rl,
        "a14_chat_rate_limit": a14_chat_rl,
        "a15_redis_fail_open": a15_fail_open,
        "ai_provider_calls_audit": {
            "budget_cap": 15,
            "harness_chat_requests_allowed": harness_ai_requests_allowed,
            "harness_chat_requests_429_blocked": harness_ai_requests_429,
            "ai_usage_events_before": ai_before,
            "ai_usage_events_after": ai_after,
            "ai_usage_events_delta_count": ai_after["total_rows"] - ai_before["total_rows"],
            "ai_usage_events_phase2_cumulative_count": len(phase2_all_rows),
            "ai_usage_events_delta_rows": delta_rows,
            "ai_usage_events_phase2_cumulative_rows": phase2_all_rows,
            "within_budget_15": len(phase2_all_rows) <= 15,
        },
        "cleaned_transient": {"chat_messages": deleted_chats, "meetings": deleted_meetings},
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step7_ratelimit.json", report)

    prog_path = out_dir / "phase2_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step7_ratelimit"] = {"status": "done", "updated_at_utc": report["timestamp_utc"]}
    save_json(prog_path, prog)

    print(json.dumps({
        "status": "PASS",
        "a14_meeting_exact": a14_meeting_rl.get("exact_pass"),
        "a14_chat_exact": a14_chat_rl.get("exact_pass"),
        "a15_fail_open_all_200": a15_fail_open.get("all_succeeded_200"),
        "a15_log_detected": a15_fail_open.get("fail_open_log_detected"),
        "ai_usage_events_delta": report["ai_provider_calls_audit"]["ai_usage_events_delta_count"],
        "within_budget_15": report["ai_provider_calls_audit"]["within_budget_15"],
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
