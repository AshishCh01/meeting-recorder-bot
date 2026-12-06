"""Phase 2 Step 8: Database profiling & query plans (A-08, A-09, A-10).

Queries pg_stat_statements (and resets/snapshots or deltas across a short controlled
request burst to measure exact queries-per-request / N+1 behavior) plus runs
EXPLAIN (ANALYZE, BUFFERS) on the hottest queries without modifying data.
"""
from __future__ import annotations

import argparse
import json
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
    get_postgres_dsn,
    save_json,
    snapshot_protected_users,
)


def _snapshot_pgss(conn: psycopg.Connection) -> dict[str, dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT queryid::text, calls, total_exec_time, mean_exec_time, max_exec_time, rows, left(query, 240)
            FROM pg_stat_statements
            ORDER BY total_exec_time DESC
            LIMIT 100
            """
        )
        out: dict[str, dict[str, Any]] = {}
        for qid, calls, tot, mean, mx, rows, qtxt in cur.fetchall():
            out[qid] = {
                "queryid": qid,
                "calls": int(calls),
                "total_exec_time_ms": float(tot),
                "mean_exec_time_ms": float(mean),
                "max_exec_time_ms": float(mx),
                "rows": int(rows),
                "query": " ".join(qtxt.split()),
            }
    return out


def _compute_pgss_delta(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    deltas = []
    for qid, a in after.items():
        b = before.get(qid)
        dc = a["calls"] - (b["calls"] if b else 0)
        dt = a["total_exec_time_ms"] - (b["total_exec_time_ms"] if b else 0.0)
        dr = a["rows"] - (b["rows"] if b else 0)
        if dc > 0:
            deltas.append({
                "queryid": qid,
                "calls_delta": dc,
                "total_exec_time_delta_ms": round(dt, 3),
                "mean_exec_ms": round(dt / dc, 3),
                "rows_delta": dr,
                "query": a["query"],
            })
    deltas.sort(key=lambda x: x["total_exec_time_delta_ms"], reverse=True)
    return deltas


def _explain(conn: psycopg.Connection, name: str, sql: str, params: tuple[Any, ...]) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) {sql}", params)
        plan_lines = [r[0] for r in cur.fetchall()]
    plan_text = "\n".join(plan_lines)
    has_seq_scan = "Seq Scan" in plan_text
    has_index_scan = ("Index Scan" in plan_text) or ("Index Only Scan" in plan_text) or ("Bitmap Index Scan" in plan_text)
    exec_time = None
    for line in plan_lines:
        if line.strip().startswith("Execution Time:"):
            try:
                exec_time = float(line.split(":")[1].strip().split()[0])
            except Exception:
                pass
    return {
        "name": name,
        "sql": sql,
        "has_seq_scan": has_seq_scan,
        "has_index_scan": has_index_scan,
        "execution_time_ms": exec_time,
        "plan_lines": plan_lines,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 2 Step 8 DB Profiling (A-08, A-09, A-10).")
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    dsn = get_postgres_dsn()
    eval_doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    users_by_email = {u["email"]: u for u in eval_doc["users"]}
    u1 = users_by_email["eval-001@example.com"]
    u_heavy = users_by_email["eval-029@example.com"]
    m1 = (eval_doc.get("sample_meetings_for_eval001") or {})["5m"]["id"]
    tok1 = EvalTokenProvider(user_id=u1["id"]).get_token()

    with psycopg.connect(dsn, connect_timeout=20) as conn:
        pre_s1 = snapshot_protected_users(conn)

        # Top cumulative pg_stat_statements snapshot
        top_cumul = list(_snapshot_pgss(conn).values())[:20]

        # N+1 / queries-per-request delta check for GET /meetings (50 requests)
        pgss_before = _snapshot_pgss(conn)
        with httpx.Client(trust_env=False, timeout=20.0) as client:
            # Warm user_row_cache first
            client.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok1}"})
            pgss_before = _snapshot_pgss(conn)
            for _ in range(50):
                r = client.get("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"})
                assert r.status_code == 200
        pgss_after_list = _snapshot_pgss(conn)
        list_deltas = _compute_pgss_delta(pgss_before, pgss_after_list)

        # N+1 / queries-per-request check for GET /meetings/{id} (30 requests)
        pgss_before_detail = _snapshot_pgss(conn)
        with httpx.Client(trust_env=False, timeout=20.0) as client:
            for _ in range(30):
                r = client.get(f"http://127.0.0.1:8000/meetings/{m1}", headers={"Authorization": f"Bearer {tok1}"})
                assert r.status_code == 200
        pgss_after_detail = _snapshot_pgss(conn)
        detail_deltas = _compute_pgss_delta(pgss_before_detail, pgss_after_detail)

        # A-10 EXPLAIN (ANALYZE, BUFFERS) on the 5 core queries
        # Zero vector literal for pgvector ANN query plan check (pure read-only SQL)
        zero_vec = "[" + ",".join(["0.0"] * 768) + "]"
        explains = [
            _explain(
                conn,
                "1_list_meetings_40_rows",
                "SELECT id, user_id, meeting_url, title, platform, status, recording_url, duration_seconds, error_message, transcript, created_at FROM public.meetings WHERE user_id = %s::uuid ORDER BY created_at DESC",
                (u1["id"],),
            ),
            _explain(
                conn,
                "2_list_meetings_1000_rows",
                "SELECT id, user_id, meeting_url, title, platform, status, recording_url, duration_seconds, error_message, transcript, created_at FROM public.meetings WHERE user_id = %s::uuid ORDER BY created_at DESC",
                (u_heavy["id"],),
            ),
            _explain(
                conn,
                "3_get_meeting_detail",
                "SELECT id, user_id, meeting_url, title, platform, status, recording_url, duration_seconds, error_message, transcript, created_at FROM public.meetings WHERE id = %s::uuid AND user_id = %s::uuid",
                (m1, u1["id"]),
            ),
            _explain(
                conn,
                "4_quota_resolve_user_sub",
                "SELECT users.plan, subscriptions.id, subscriptions.status, subscriptions.current_period_start, subscriptions.current_period_end FROM public.users LEFT OUTER JOIN public.subscriptions ON subscriptions.user_id = users.id WHERE users.id = %s::uuid",
                (u1["id"],),
            ),
            _explain(
                conn,
                "5_vector_search_chunks_filtered",
                "SELECT id, meeting_id, chunk_index FROM public.meeting_chunks WHERE meeting_id = %s::uuid ORDER BY embedding <=> %s::vector LIMIT 6",
                (m1, zero_vec),
            ),
        ]

        # Save raw EXPLAIN text files
        exp_dir = out_dir / "raw" / "explain"
        exp_dir.mkdir(parents=True, exist_ok=True)
        for ex in explains:
            (exp_dir / f"{ex['name']}.txt").write_text("\n".join(ex["plan_lines"]) + "\n", encoding="utf-8")

        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)

    report = {
        "metric_ids": ["A-09", "A-10"],
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "pg_stat_statements_top20_cumulative": top_cumul,
        "list_meetings_50req_pgss_deltas": list_deltas,
        "meeting_detail_30req_pgss_deltas": detail_deltas,
        "explains": explains,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step8_db_profile.json", report)

    prog_path = out_dir / "phase2_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step8_db_profile"] = {"status": "done", "updated_at_utc": report["timestamp_utc"]}
    save_json(prog_path, prog)

    print(json.dumps({
        "status": "PASS",
        "explains": [
            {
                "name": e["name"],
                "exec_ms": e["execution_time_ms"],
                "seq_scan": e["has_seq_scan"],
                "index_scan": e["has_index_scan"],
            }
            for e in explains
        ],
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
