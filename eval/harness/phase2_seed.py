"""Phase 2 Step 1: Safe eval user creation and synthetic meeting seeding (S1-S4).

Creates:
  - 20 team users for load (eval-001..eval-020@example.com), 40 meetings each (800)
  - 3 free users (eval-021..eval-023@example.com), 0 meetings
  - 3 pro users (eval-024..eval-026@example.com), 0 meetings
  - 3 heavy team users for pagination (eval-027..eval-029@example.com): 10, 100, 1000 meetings (1110)

Total seeded meetings = 1,910 completed meetings with synthetic 5/30/60-min transcripts,
tagged EVAL_ in title, no chunks/embeddings. Never prints or stores secrets/passwords.
"""
from __future__ import annotations

import argparse
import json
import random
import secrets
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eval.harness.safety import (
    BACKEND_ENV_PATH,
    EVAL_USERS_PATH,
    PROTECTED_EXISTING_USER_IDS,
    check_no_active_meetings,
    compare_protected_snapshots,
    get_postgres_dsn,
    load_dotenv_dict,
    measure_db_sizes,
    save_json,
    snapshot_protected_users,
)

SEED_RNG_NUMBER = 20261206
SIZE_CAP_MB = 250.0
TOTAL_FREE_TIER_CAP_MB = 500.0

USER_SPECS: list[dict[str, Any]] = []
for i in range(1, 21):
    USER_SPECS.append({
        "email": f"eval-{i:03d}@example.com",
        "plan": "team",
        "role": "load",
        "target_meetings": 40,
    })
for idx, i in enumerate(range(21, 24), start=1):
    USER_SPECS.append({
        "email": f"eval-{i:03d}@example.com",
        "plan": "free",
        "role": f"free_{idx}",
        "target_meetings": 0,
    })
for idx, i in enumerate(range(24, 27), start=1):
    USER_SPECS.append({
        "email": f"eval-{i:03d}@example.com",
        "plan": "pro",
        "role": f"pro_{idx}",
        "target_meetings": 0,
    })
for i, cnt in [(27, 10), (28, 100), (29, 1000)]:
    USER_SPECS.append({
        "email": f"eval-{i:03d}@example.com",
        "plan": "team",
        "role": f"heavy_{cnt}",
        "target_meetings": cnt,
    })


_TOPICS = [
    "Q4 Platform Architecture Review",
    "Backend Latency Optimization Sync",
    "Incident Postmortem & SLO Alignment",
    "Customer Onboarding Funnel Metrics",
    "Database Connection Pool Tuning",
    "Quarterly Roadmap & Resource Planning",
    "Retrieval Pipeline Accuracy Check-in",
    "Release Readiness & Rollback Plan",
]

_SENTENCE_POOL = [
    "We observed p95 latency rise once database pool wait events began climbing above three seconds.",
    "Separating local JWT signature checks from the in-memory user cache will isolate where the speedup comes from.",
    "Action items from last week were reviewed, and owners confirmed the migration rollout stays behind a feature flag.",
    "Audio sink isolation keeps concurrent recorder sessions independent on Linux without mixing Chromium streams.",
    "Billing period windows count from subscription activation rather than calendar month boundaries.",
    "Rate limits remain per user in Redis fixed windows and fail open within half a second if Redis restarts.",
    "Let us capture both compressed and uncompressed response payloads to quantify bandwidth savings cleanly.",
    "We should verify index usage with EXPLAIN ANALYZE before changing query filters on meetings.",
]


def _fmt_ts(sec: int) -> str:
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def build_synthetic_transcript(rng: random.Random, title: str, duration_minutes: int) -> dict[str, Any]:
    """Generate a compact, realistic MeetIQ transcript matching production JSON schema."""
    # ~32 turns for 5m, ~120 for 30m, ~240 for 60m -> avg ~18 KB uncompressed JSON,
    # keeping 1000-meeting GET /meetings payload ~18 MB and DB footprint well within S4 budget.
    turns_map = {5: 28, 30: 110, 60: 210}
    n_turns = turns_map[duration_minutes]
    total_seconds = duration_minutes * 60
    step = max(1, total_seconds // n_turns)

    conversation = []
    for idx in range(n_turns):
        t0 = idx * step
        t1 = min(total_seconds, t0 + step - 1)
        s1 = _SENTENCE_POOL[(idx + rng.randrange(len(_SENTENCE_POOL))) % len(_SENTENCE_POOL)]
        conversation.append({
            "text": f"Speaker {(idx % 4) + 1}: {s1}",
            "timestamp_start": _fmt_ts(t0),
            "timestamp_end": _fmt_ts(t1),
        })

    return {
        "title": title,
        "summary": (
            f"Synthetic {duration_minutes}-minute evaluation meeting covering {_TOPICS[rng.randrange(len(_TOPICS))]}. "
            + " ".join(_SENTENCE_POOL[:3])
        ),
        "conclusion": "The team agreed on next verification steps, rollback thresholds, and owners for follow-up.",
        "key_points": [
            _SENTENCE_POOL[0],
            _SENTENCE_POOL[1],
            _SENTENCE_POOL[3],
            _SENTENCE_POOL[5],
        ],
        "action_items": [
            {
                "item": "Verify query plans on meetings and chat_messages indexes.",
                "owner": "Backend Engineering",
                "due_date": "2026-12-15",
                "timestamp": _fmt_ts(total_seconds // 3),
            },
            {
                "item": "Record baseline p50, p95, p99 and pool metrics across load steps.",
                "owner": "QA Benchmarking",
                "due_date": "2026-12-16",
                "timestamp": _fmt_ts((total_seconds * 2) // 3),
            },
        ],
        "conversation": conversation,
    }


def _list_existing_supabase_auth_users(supabase_url: str, service_key: str) -> dict[str, dict[str, Any]]:
    by_email: dict[str, dict[str, Any]] = {}
    page = 1
    per_page = 200
    headers = {"apikey": service_key, "Authorization": f"Bearer {service_key}"}
    with httpx.Client(timeout=20.0) as client:
        while True:
            resp = client.get(
                f"{supabase_url}/auth/v1/admin/users",
                params={"page": page, "per_page": per_page},
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
            users = data.get("users") if isinstance(data, dict) else data
            if not users:
                break
            for u in users:
                email = (u.get("email") or "").lower()
                if email:
                    by_email[email] = u
            if len(users) < per_page:
                break
            page += 1
    return by_email


def _ensure_auth_user(
    client: httpx.Client,
    supabase_url: str,
    service_key: str,
    existing_by_email: dict[str, dict[str, Any]],
    email: str,
) -> tuple[str, bool]:
    """Return (user_id, created_new) using Supabase Admin API with email_confirm=true."""
    found = existing_by_email.get(email.lower())
    if found:
        return str(found["id"]), False

    headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
    }
    # Ephemeral high-entropy password, never logged or saved (EvalTokenProvider uses Admin generate_link).
    ephemeral_pw = secrets.token_urlsafe(32)
    resp = client.post(
        f"{supabase_url}/auth/v1/admin/users",
        headers=headers,
        json={
            "email": email,
            "password": ephemeral_pw,
            "email_confirm": True,
            "user_metadata": {"eval_user": True},
        },
    )
    resp.raise_for_status()
    payload = resp.json()
    uid = payload.get("id") or (payload.get("user") or {}).get("id")
    if not uid:
        raise RuntimeError(f"Admin user create missing id for {email}")
    return str(uid), True


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed Phase 2 eval users and completed meetings safely (S1-S4).")
    parser.add_argument("--out-dir", required=True, help="Phase 2 run directory for seed report JSON")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    env = load_dotenv_dict(BACKEND_ENV_PATH)
    supabase_url = (env.get("SUPABASE_URL") or "").rstrip("/")
    service_key = env.get("SUPABASE_KEY") or ""
    if not supabase_url or not service_key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY required in backend/.env")

    dsn = get_postgres_dsn()

    with psycopg.connect(dsn, connect_timeout=20) as conn:
        pre_s1 = snapshot_protected_users(conn)
        pre_sizes = measure_db_sizes(conn)
        active_check = check_no_active_meetings(conn)

        if not active_check["ok"]:
            raise RuntimeError(f"S5 ABORT: Active non-terminal meetings found before seeding: {active_check['active_meetings']}")

        # S4 Size projection BEFORE creating rows
        rng = random.Random(SEED_RNG_NUMBER)
        total_target_meetings = sum(s["target_meetings"] for s in USER_SPECS)
        sample_5 = len(json.dumps(build_synthetic_transcript(rng, "EVAL_SAMPLE_5", 5)))
        sample_30 = len(json.dumps(build_synthetic_transcript(rng, "EVAL_SAMPLE_30", 30)))
        sample_60 = len(json.dumps(build_synthetic_transcript(rng, "EVAL_SAMPLE_60", 60)))
        avg_raw_bytes = (sample_5 + sample_30 + sample_60) / 3.0
        # Conservative upper-bound projection: assume zero TOAST compression + 1.5x row/index overhead
        projected_seed_mb = (total_target_meetings * avg_raw_bytes * 1.5) / (1024 * 1024)
        projected_total_mb = pre_sizes["database_mb"] + projected_seed_mb

        if projected_total_mb > SIZE_CAP_MB:
            abort_payload = {
                "status": "NEEDS_DECISION",
                "reason": (
                    f"S4 ABORT: Projected DB size {projected_total_mb:.2f} MB exceeds 50% cap ({SIZE_CAP_MB} MB of {TOTAL_FREE_TIER_CAP_MB} MB)."
                ),
                "pre_sizes": pre_sizes,
                "projected_seed_mb": round(projected_seed_mb, 3),
                "projected_total_mb": round(projected_total_mb, 3),
            }
            save_json(out_dir / "s1_s4_seed_report.json", abort_payload)
            print(json.dumps(abort_payload, indent=2))
            return 2

        # Step A: Create/resolve Supabase Auth users via Admin API
        existing_auth = _list_existing_supabase_auth_users(supabase_url, service_key)
        eval_users_records: list[dict[str, Any]] = []
        created_auth_count = 0
        with httpx.Client(timeout=20.0) as client:
            for spec in USER_SPECS:
                uid, created_new = _ensure_auth_user(
                    client, supabase_url, service_key, existing_auth, spec["email"]
                )
                if uid in PROTECTED_EXISTING_USER_IDS:
                    raise RuntimeError(f"Safety violation: Auth user {uid} is in protected list!")
                if created_new:
                    created_auth_count += 1
                eval_users_records.append({
                    "id": uid,
                    "email": spec["email"],
                    "plan": spec["plan"],
                    "role": spec["role"],
                    "target_meetings": spec["target_meetings"],
                })

        # Step B: Upsert public.users + active subscriptions for pro/team eval users
        now_utc = datetime.now(timezone.utc)
        period_end = now_utc + timedelta(days=365)
        with conn.cursor() as cur:
            for u in eval_users_records:
                cur.execute(
                    """
                    INSERT INTO public.users (id, email, bot_display_name, plan, created_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET plan = EXCLUDED.plan
                    """,
                    (u["id"], u["email"], "MeetIQ Notetaker", u["plan"], now_utc),
                )
                if u["plan"] in ("pro", "team"):
                    cur.execute("SELECT id FROM public.subscriptions WHERE user_id = %s", (u["id"],))
                    sub_row = cur.fetchone()
                    if sub_row is None:
                        cur.execute(
                            """
                            INSERT INTO public.subscriptions
                              (id, user_id, plan, status, seats, current_period_start, current_period_end, cancel_at_period_end, created_at, updated_at)
                            VALUES (%s, %s, %s, 'active', 1, %s, %s, false, %s, %s)
                            """,
                            (str(uuid.uuid4()), u["id"], u["plan"], now_utc, period_end, now_utc, now_utc),
                        )
                    else:
                        cur.execute(
                            """
                            UPDATE public.subscriptions
                               SET plan = %s, status = 'active', current_period_start = %s, current_period_end = %s, updated_at = %s
                             WHERE user_id = %s
                            """,
                            (u["plan"], now_utc, period_end, now_utc, u["id"]),
                        )

        # Step C: Seed completed meetings for eval users (idempotent: fill up to target_meetings)
        # Pre-generate 3 transcript templates per duration (5, 30, 60 min) for fast, deterministic batch seeding
        template_rng = random.Random(SEED_RNG_NUMBER)
        templates: dict[int, list[Jsonb]] = {5: [], 30: [], 60: []}
        for dur in (5, 30, 60):
            for k in range(3):
                tr = build_synthetic_transcript(template_rng, f"EVAL_Template_{dur}m_{k}", dur)
                templates[dur].append(Jsonb(tr))

        inserted_meetings = 0
        durations_cycle = [5, 30, 60]
        with conn.cursor() as cur:
            for u_idx, u in enumerate(eval_users_records):
                target = int(u["target_meetings"])
                if target <= 0:
                    continue
                cur.execute(
                    "SELECT count(*) FROM public.meetings WHERE user_id = %s AND title LIKE 'EVAL_%%'",
                    (u["id"],),
                )
                existing_cnt = int(cur.fetchone()[0])
                to_add = max(0, target - existing_cnt)
                if to_add == 0:
                    continue

                rows_to_insert = []
                for m_idx in range(existing_cnt, target):
                    dur_min = durations_cycle[(u_idx + m_idx) % 3]
                    tpl = templates[dur_min][m_idx % len(templates[dur_min])]
                    title = f"EVAL_{u['email'].split('@')[0]}_{m_idx + 1:04d}_{dur_min}m"
                    created_ts = now_utc - timedelta(minutes=15 * (m_idx + 1) + u_idx)
                    mid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"meetiq-eval:{u['email']}:{m_idx + 1:04d}"))
                    url = f"https://meet.google.com/eval-{u_idx:02d}-{m_idx:04d}"
                    rows_to_insert.append((
                        mid,
                        u["id"],
                        url,
                        title,
                        "google",
                        "completed",
                        dur_min * 60,
                        tpl,
                        created_ts,
                        created_ts,
                    ))

                cur.executemany(
                    """
                    INSERT INTO public.meetings
                      (id, user_id, meeting_url, title, platform, status, duration_seconds, transcript, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    rows_to_insert,
                )
                inserted_meetings += len(rows_to_insert)

        conn.commit()

        # Verify S1 invariant and record post-seed sizes
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)
        if not s1_cmp["invariant_preserved"]:
            raise RuntimeError(f"S1 INVARIANT VIOLATION: {s1_cmp['diffs']}")

        post_sizes = measure_db_sizes(conn)

        # Pick 3 representative meeting ids (5m, 30m, 60m) for the first load user & first heavy user for PDF/detail tests
        sample_meetings: dict[str, dict[str, str]] = {}
        with conn.cursor() as cur:
            first_load_id = eval_users_records[0]["id"]
            for dur in (5, 30, 60):
                cur.execute(
                    "SELECT id::text, title, duration_seconds FROM public.meetings WHERE user_id = %s AND duration_seconds = %s ORDER BY created_at DESC LIMIT 1",
                    (first_load_id, dur * 60),
                )
                row = cur.fetchone()
                if row:
                    sample_meetings[f"{dur}m"] = {"id": row[0], "title": row[1], "user_id": first_load_id}

    # Save eval/env/eval_users.json WITHOUT secrets/passwords
    eval_users_doc = {
        "supabase_project_ref": "lyejogxoqlpskvhrlwcg",
        "note": "Eval-only accounts created via Supabase Admin API (email_confirm=true). No passwords or keys stored.",
        "protected_existing_user_ids": PROTECTED_EXISTING_USER_IDS,
        "users": eval_users_records,
        "sample_meetings_for_eval001": sample_meetings,
    }
    save_json(EVAL_USERS_PATH, eval_users_doc)

    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "random_seed": SEED_RNG_NUMBER,
        "size_cap_mb": SIZE_CAP_MB,
        "total_free_tier_cap_mb": TOTAL_FREE_TIER_CAP_MB,
        "sample_transcript_raw_bytes": {"5m": sample_5, "30m": sample_30, "60m": sample_60, "avg": round(avg_raw_bytes, 1)},
        "projected_seed_mb_conservative": round(projected_seed_mb, 3),
        "projected_total_mb_conservative": round(projected_total_mb, 3),
        "created_auth_users": created_auth_count,
        "total_eval_users": len(eval_users_records),
        "inserted_meetings": inserted_meetings,
        "pre_sizes": pre_sizes,
        "post_sizes": post_sizes,
        "s1_pre_snapshot": pre_s1,
        "s1_post_snapshot": post_s1,
        "s1_comparison": s1_cmp,
        "s5_active_check": active_check,
    }
    save_json(out_dir / "s1_s4_seed_report.json", report)
    print(json.dumps({
        "status": "PASS",
        "created_auth_users": created_auth_count,
        "inserted_meetings": inserted_meetings,
        "db_mb_before": pre_sizes["database_mb"],
        "db_mb_after": post_sizes["database_mb"],
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
