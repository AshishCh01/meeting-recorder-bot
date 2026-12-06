"""Complementary Phase 2 probes: A-15 fail-open under sync dispatch + AUTH_FALLBACK_ENABLED rescue."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eval.harness.auth import EvalTokenProvider
from eval.harness.safety import (
    EVAL_USERS_PATH,
    compare_protected_snapshots,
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()
    out_dir = Path(args.out_dir)

    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    u1 = eval_doc["users"][0]
    tok1 = EvalTokenProvider(user_id=u1["id"]).get_token()
    dsn = get_postgres_dsn()

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)

    # 1. A-15 Redis fail-open with BOT_DISPATCH_USE_QUEUE=false + bot-stub (0 AI calls)
    stub_proc = subprocess.Popen(
        [sys.executable, str(ROOT / "eval" / "harness" / "fault" / "recorder_stub.py"), "--port", "13000"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(1.0)
    sync_reqs = []
    sync_logs = []
    fallback_reqs = []
    fallback_logs = []
    try:
        _compose_up("eval/docker-compose.phase2-rl-sync.yml")
        subprocess.run(["docker", "compose", "stop", "redis"], cwd=ROOT, check=True, capture_output=True, text=True, timeout=30)
        time.sleep(1.0)
        with httpx.Client(trust_env=False, timeout=15.0) as c:
            for i in range(1, 6):
                t0 = time.perf_counter()
                r = c.post(
                    "http://127.0.0.1:8000/meetings",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"meeting_url": f"https://meet.google.com/rlsync-{i:03d}"},
                )
                sync_reqs.append({"seq": i, "status_code": r.status_code, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)})

        logs_p = subprocess.run(["docker", "compose", "logs", "--no-color", "--since", "40s", "backend"], cwd=ROOT, capture_output=True, text=True, timeout=15)
        sync_logs = [ln for ln in logs_p.stdout.splitlines() if "failing open" in ln.lower()]
        subprocess.run(["docker", "compose", "start", "redis"], cwd=ROOT, check=True, capture_output=True, text=True, timeout=30)

        # 2. AUTH_FALLBACK_ENABLED probe (mismatch JWT_AUDIENCE triggers local failure -> Supabase fallback rescues -> 200 OK)
        _compose_up("eval/docker-compose.phase2-auth-fallback.yml")
        with httpx.Client(trust_env=False, timeout=15.0) as c:
            for i in range(1, 6):
                t0 = time.perf_counter()
                r = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok1}"})
                fallback_reqs.append({"seq": i, "status_code": r.status_code, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)})
        logs_fb = subprocess.run(["docker", "compose", "logs", "--no-color", "--since", "30s", "backend"], cwd=ROOT, capture_output=True, text=True, timeout=15)
        fallback_logs = [ln for ln in logs_fb.stdout.splitlines() if "fallback" in ln.lower() or "auth" in ln.lower()][-8:]
    finally:
        subprocess.run(["docker", "compose", "start", "redis"], cwd=ROOT, capture_output=True, text=True, timeout=30)
        _compose_up("eval/docker-compose.phase2.yml")
        stub_proc.terminate()
        try:
            stub_proc.wait(timeout=5)
        except Exception:
            stub_proc.kill()

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.meetings WHERE user_id = %s AND meeting_url LIKE 'https://meet.google.com/rlsync-%%'", (u1["id"],))
            cleaned = cur.rowcount
        conn.commit()
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)

    res = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "a15_sync_dispatch_fail_open": {
            "all_200": all(x["status_code"] == 200 for x in sync_reqs),
            "fail_open_log_detected": len(sync_logs) > 0,
            "sample_logs": sync_logs[:5],
            "requests": sync_reqs,
            "cleaned_rows": cleaned,
        },
        "auth_fallback_rescue_probe": {
            "all_200": all(x["status_code"] == 200 for x in fallback_reqs),
            "requests": fallback_reqs,
            "sample_logs": fallback_logs,
        },
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step6_step7_extra_probes.json", res)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
