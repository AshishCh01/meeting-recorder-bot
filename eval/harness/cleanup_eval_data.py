"""Cleanup script for Phase 2+ eval users and EVAL_* synthetic rows.

Defaults to --dry-run (prints counts without deleting anything).
Deletion executes ONLY when --confirm is explicitly supplied, and is strictly
restricted to eval user IDs listed in eval/env/eval_users.json (never touches
protected pre-existing users).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eval.harness.safety import (
    BACKEND_ENV_PATH,
    EVAL_USERS_PATH,
    PROTECTED_EXISTING_USER_IDS,
    compare_protected_snapshots,
    get_postgres_dsn,
    load_dotenv_dict,
    snapshot_protected_users,
)


def _load_eval_targets() -> list[dict[str, Any]]:
    if not EVAL_USERS_PATH.exists():
        raise RuntimeError(f"Missing {EVAL_USERS_PATH}")
    doc = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))
    users = doc.get("users")
    if not isinstance(users, list):
        raise RuntimeError("eval_users.json does not contain a 'users' list")

    protected = set(PROTECTED_EXISTING_USER_IDS)
    targets = []
    for u in users:
        uid = str(u.get("id") or "")
        email = str(u.get("email") or "")
        if not uid or uid in protected:
            raise RuntimeError(f"Refusing protected or empty user id: {uid!r}")
        if not (email.startswith("eval-") and email.endswith("@example.com")):
            raise RuntimeError(f"Refusing non-eval email {email!r}")
        targets.append(u)
    return targets


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean up MeetIQ eval data (dry-run by default).")
    parser.add_argument("--dry-run", action="store_true", help="Report counts only without deleting (default)")
    parser.add_argument("--confirm", action="store_true", help="Actually delete eval users and their rows")
    args = parser.parse_args()

    dry_run = args.dry_run or (not args.confirm)
    targets = _load_eval_targets()
    uids = [t["id"] for t in targets]

    dsn = get_postgres_dsn()
    env = load_dotenv_dict(BACKEND_ENV_PATH)
    supabase_url = (env.get("SUPABASE_URL") or "").rstrip("/")
    service_key = env.get("SUPABASE_KEY") or ""

    counts: dict[str, int] = {}
    with psycopg.connect(dsn, connect_timeout=20) as conn:
        pre_s1 = snapshot_protected_users(conn)
        count_queries = [
            ("meeting_chunks", "SELECT count(*) FROM public.meeting_chunks mc JOIN public.meetings m ON m.id = mc.meeting_id WHERE m.user_id::text = ANY(%s)"),
            ("chat_messages", "SELECT count(*) FROM public.chat_messages WHERE user_id::text = ANY(%s)"),
            ("ask_ai_messages", "SELECT count(*) FROM public.ask_ai_messages WHERE user_id::text = ANY(%s)"),
            ("ask_ai_conversations", "SELECT count(*) FROM public.ask_ai_conversations WHERE user_id::text = ANY(%s)"),
            ("ai_usage_events", "SELECT count(*) FROM public.ai_usage_events WHERE user_id::text = ANY(%s) OR meeting_id IN (SELECT id FROM public.meetings WHERE user_id::text = ANY(%s))"),
            ("payments", "SELECT count(*) FROM public.payments WHERE user_id::text = ANY(%s)"),
            ("subscriptions", "SELECT count(*) FROM public.subscriptions WHERE user_id::text = ANY(%s)"),
            ("calendar_connections", "SELECT count(*) FROM public.calendar_connections WHERE user_id::text = ANY(%s)"),
            ("meetings", "SELECT count(*) FROM public.meetings WHERE user_id::text = ANY(%s)"),
            ("users", "SELECT count(*) FROM public.users WHERE id::text = ANY(%s)"),
        ]
        with conn.cursor() as cur:
            for tname, q in count_queries:
                if tname == "ai_usage_events":
                    cur.execute(q, (uids, uids))
                else:
                    cur.execute(q, (uids,))
                counts[tname] = int(cur.fetchone()[0])

        if dry_run:
            summary = {
                "mode": "DRY_RUN",
                "target_eval_users": len(uids),
                "would_delete_rows": counts,
                "protected_users_snapshot": pre_s1,
            }
            print(json.dumps(summary, indent=2))
            return 0

        # Delete strictly scoped to eval uids in dependency order
        delete_queries = [
            "DELETE FROM public.meeting_chunks WHERE meeting_id IN (SELECT id FROM public.meetings WHERE user_id::text = ANY(%s))",
            "DELETE FROM public.chat_messages WHERE user_id::text = ANY(%s)",
            "DELETE FROM public.ask_ai_messages WHERE user_id::text = ANY(%s)",
            "DELETE FROM public.ask_ai_conversations WHERE user_id::text = ANY(%s)",
            "DELETE FROM public.ai_usage_events WHERE user_id::text = ANY(%s) OR meeting_id IN (SELECT id FROM public.meetings WHERE user_id::text = ANY(%s))",
            "DELETE FROM public.payments WHERE user_id::text = ANY(%s)",
            "DELETE FROM public.subscriptions WHERE user_id::text = ANY(%s)",
            "DELETE FROM public.calendar_connections WHERE user_id::text = ANY(%s)",
            "DELETE FROM public.meetings WHERE user_id::text = ANY(%s)",
            "DELETE FROM public.users WHERE id::text = ANY(%s)",
        ]
        with conn.cursor() as cur:
            for dq in delete_queries:
                if "ai_usage_events" in dq:
                    cur.execute(dq, (uids, uids))
                else:
                    cur.execute(dq, (uids,))
        conn.commit()

        post_s1 = snapshot_protected_users(conn)
        cmp_res = compare_protected_snapshots(pre_s1, post_s1)
        if not cmp_res["invariant_preserved"]:
            raise RuntimeError(f"S1 INVARIANT VIOLATION AFTER CLEANUP: {cmp_res['diffs']}")

    auth_deleted = 0
    if supabase_url and service_key:
        headers = {"apikey": service_key, "Authorization": f"Bearer {service_key}"}
        with httpx.Client(timeout=20.0) as client:
            for uid in uids:
                resp = client.delete(f"{supabase_url}/auth/v1/admin/users/{uid}", headers=headers)
                if resp.status_code in (200, 204, 404):
                    auth_deleted += 1

    print(json.dumps({
        "mode": "CONFIRMED_DELETE",
        "deleted_row_counts": counts,
        "deleted_auth_users": auth_deleted,
        "s1_invariant_preserved": True,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
