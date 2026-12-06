"""Shared Safety Rules (S1-S5) & DB helpers for Phase 2+ evaluations.

Protected existing users must NEVER have any row modified, deleted, or locked.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parents[2]
ENV_ROOT = (
    Path(os.environ["MEETIQ_SUT_DIR"])
    if os.environ.get("MEETIQ_SUT_DIR")
    else (ROOT if (ROOT / "backend" / ".env").exists() else Path(r"E:\meeting-recorder-bot"))
)
BACKEND_ENV_PATH = ENV_ROOT / "backend" / ".env"
EVAL_USERS_PATH = ENV_ROOT / "eval" / "env" / "eval_users.json"

# Explicitly verified 5 pre-existing non-eval user UUIDs on Supabase project lyejogxoqlpskvhrlwcg
PROTECTED_EXISTING_USER_IDS = [
    "2914d2d2-ae01-47cf-a367-05e8817f9217",
    "3e41d1b9-3f2d-4e85-b801-b3a6e257b347",
    "6a8f1601-70b0-4b6a-8292-6b6a82fff27d",
    "6f0d0bb8-8d15-4277-9642-f54bfa06face",
    "a010a474-f628-4349-b238-271309b09fa4",
]


def load_dotenv_dict(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def get_postgres_dsn() -> str:
    env = load_dotenv_dict(BACKEND_ENV_PATH)
    dsn = env.get("DATABASE_URL") or ""
    if not dsn:
        raise RuntimeError("DATABASE_URL not found in backend/.env")
    return dsn.replace("postgresql+psycopg://", "postgresql://", 1)


def _hash_rows(rows: list[tuple[Any, ...]]) -> str:
    payload = "\n".join("|".join(str(x) for x in r) for r in rows).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def snapshot_protected_users(
    conn: psycopg.Connection,
    protected_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Capture row counts and SHA-256 hashes of sorted IDs across every table for protected users."""
    uids = sorted(protected_ids or PROTECTED_EXISTING_USER_IDS)
    table_specs = [
        ("users", "SELECT id::text, plan, bot_display_name FROM public.users WHERE id::text = ANY(%s) ORDER BY id::text"),
        ("meetings", "SELECT id::text, user_id::text, status, coalesce(title,''), coalesce(updated_at::text,'') FROM public.meetings WHERE user_id::text = ANY(%s) ORDER BY id::text"),
        ("meeting_chunks", "SELECT mc.id::text, mc.meeting_id::text FROM public.meeting_chunks mc JOIN public.meetings m ON m.id = mc.meeting_id WHERE m.user_id::text = ANY(%s) ORDER BY mc.id::text"),
        ("chat_messages", "SELECT id::text, meeting_id::text, user_id::text FROM public.chat_messages WHERE user_id::text = ANY(%s) ORDER BY id"),
        ("ai_usage_events", "SELECT id::text, operation, provider, outcome FROM public.ai_usage_events WHERE user_id::text = ANY(%s) ORDER BY id"),
        ("ask_ai_conversations", "SELECT id::text, user_id::text, title FROM public.ask_ai_conversations WHERE user_id::text = ANY(%s) ORDER BY id::text"),
        ("ask_ai_messages", "SELECT id::text, conversation_id::text, user_id::text FROM public.ask_ai_messages WHERE user_id::text = ANY(%s) ORDER BY id"),
        ("calendar_connections", "SELECT id::text, user_id::text FROM public.calendar_connections WHERE user_id::text = ANY(%s) ORDER BY id::text"),
        ("subscriptions", "SELECT id::text, user_id::text, plan, status FROM public.subscriptions WHERE user_id::text = ANY(%s) ORDER BY id::text"),
        ("payments", "SELECT id::text, user_id::text, status, razorpay_order_id FROM public.payments WHERE user_id::text = ANY(%s) ORDER BY id::text"),
    ]
    tables: dict[str, dict[str, Any]] = {}
    with conn.cursor() as cur:
        for tname, query in table_specs:
            cur.execute(query, (uids,))
            rows = cur.fetchall()
            tables[tname] = {
                "count": len(rows),
                "sha256": _hash_rows(rows),
            }
    return {
        "protected_user_ids": uids,
        "tables": tables,
    }


def compare_protected_snapshots(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    diffs: list[dict[str, Any]] = []
    b_tables = baseline.get("tables") or {}
    c_tables = current.get("tables") or {}
    for tname in sorted(set(b_tables) | set(c_tables)):
        b_entry = b_tables.get(tname) or {}
        c_entry = c_tables.get(tname) or {}
        if b_entry != c_entry:
            diffs.append({
                "table": tname,
                "baseline": b_entry,
                "current": c_entry,
            })
    return {
        "invariant_preserved": len(diffs) == 0,
        "diffs": diffs,
    }


def measure_db_sizes(conn: psycopg.Connection) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_database_size(current_database()), pg_size_pretty(pg_database_size(current_database()))")
        db_bytes, db_pretty = cur.fetchone()
        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
        )
        tables: dict[str, Any] = {}
        for (tname,) in cur.fetchall():
            cur.execute(
                f"SELECT count(*), pg_total_relation_size('public.{tname}'), pg_size_pretty(pg_total_relation_size('public.{tname}')) FROM public.{tname}"
            )
            cnt, rbytes, rpretty = cur.fetchone()
            tables[tname] = {"rows": int(cnt), "total_bytes": int(rbytes), "pretty": rpretty}
    return {
        "database_bytes": int(db_bytes),
        "database_mb": round(int(db_bytes) / (1024 * 1024), 3),
        "database_pretty": db_pretty,
        "tables": tables,
    }


def check_no_active_meetings(conn: psycopg.Connection) -> dict[str, Any]:
    active_statuses = ("queued", "joining", "waiting_for_admission", "recording", "uploading", "transcribing")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id::text, status, title FROM public.meetings WHERE status = ANY(%s)",
            (list(active_statuses),),
        )
        rows = cur.fetchall()
    return {
        "active_count": len(rows),
        "ok": len(rows) == 0,
        "active_meetings": [{"id": r[0], "status": r[1], "title": r[2]} for r in rows],
    }


def count_ai_usage_events(conn: psycopg.Connection) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*), coalesce(max(id), 0) FROM public.ai_usage_events")
        cnt, max_id = cur.fetchone()
    return {"total_rows": int(cnt), "max_id": int(max_id)}


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
