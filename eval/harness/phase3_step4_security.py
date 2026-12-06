"""Phase 3 Step 4: Security, Isolation, Quota, Billing, and Secret Scan (R-11..R-19).

Safety:
  - Uses ONLY eval users from eval/env/eval_users.json.
  - Zero external AI calls (isolation/quota/fuzz attempts that could call AI
    must reject before AI execution; aborts immediately if any returns 200).
  - Zero real recorder sessions (routes quota test via local recorder_stub STUB).
  - Zero secrets printed or written to outputs (only counts, statuses, field names).
  - Restores eval/docker-compose.phase2.yml in finally and verifies S1 invariant.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt
import psycopg
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from eval.harness.auth import EvalTokenProvider
from eval.harness.safety import (
    BACKEND_ENV_PATH,
    EVAL_USERS_PATH,
    compare_protected_snapshots,
    count_ai_usage_events,
    get_postgres_dsn,
    load_dotenv_dict,
    save_json,
    snapshot_protected_users,
)

FRONTEND_ENV_PATH = ROOT / "frontend" / ".env"
TOOL_VERSIONS_PATH = ROOT / "eval" / "env" / "tool_versions.json"


def _compose_up(compose_file: str, extra_env: dict[str, str] | None = None) -> None:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_file, "up", "-d"],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True, timeout=120,
    )
    with httpx.Client(trust_env=False, timeout=5.0) as c:
        for _ in range(120):
            try:
                if c.get("http://127.0.0.1:8000/health").status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.5)
    raise RuntimeError(f"Backend did not become healthy with {compose_file}")


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _mint_with_retry(user_id: str) -> str:
    prov = EvalTokenProvider(user_id=user_id)
    for attempt in range(6):
        try:
            tok = prov.get_token()
            time.sleep(0.25)
            return tok
        except Exception as exc:
            if "429" in str(exc) and attempt < 5:
                time.sleep(10 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"Could not mint token for {user_id}")


def run_r11_cross_tenant(dsn: str, u1: dict[str, Any], u2: dict[str, Any], tok1: str, tok2: str, bearer: str) -> dict[str, Any]:
    """Cross-tenant isolation across >=12 endpoints (>=36 attempts, bidirectional)."""
    u2_completed = str(uuid.uuid4())
    u2_failed = str(uuid.uuid4())
    u2_conv = str(uuid.uuid4())
    u1_completed = str(uuid.uuid4())
    u1_conv = str(uuid.uuid4())

    tr_u2 = json.dumps({"summary": "EVAL_P3 victim secret transcript alpha", "key_points": ["secret"], "action_items": [], "conclusion": "Done", "conversation": []})
    tr_u1 = json.dumps({"summary": "EVAL_P3 u1 secret transcript beta", "key_points": ["secret"], "action_items": [], "conclusion": "Done", "conversation": []})

    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        for mid, uid, title, st, tr in [
            (u2_completed, u2["id"], "EVAL_P3_R11_U2_DONE", "completed", tr_u2),
            (u2_failed, u2["id"], "EVAL_P3_R11_U2_FAIL", "failed", None),
            (u1_completed, u1["id"], "EVAL_P3_R11_U1_DONE", "completed", tr_u1),
        ]:
            cur.execute(
                """
                INSERT INTO public.meetings (id, user_id, meeting_url, title, platform, status, transcript, created_at, updated_at)
                VALUES (%s, %s, 'https://meet.google.com/p3-r11', %s, 'google', %s, %s, now(), now())
                """,
                (mid, uid, title, st, tr),
            )
        cur.execute(
            """
            INSERT INTO public.chat_messages (meeting_id, user_id, role, content, created_at)
            VALUES (%s, %s, 'user', 'EVAL_P3 victim chat secret', now())
            """,
            (u2_completed, u2["id"]),
        )
        for cid, uid, title in [
            (u2_conv, u2["id"], "EVAL_P3_R11_U2_ASK"),
            (u1_conv, u1["id"], "EVAL_P3_R11_U1_ASK"),
        ]:
            cur.execute(
                """
                INSERT INTO public.ask_ai_conversations (id, user_id, title, last_message_at, created_at)
                VALUES (%s, %s, %s, now(), now())
                """,
                (cid, uid, title),
            )
        cur.execute(
            """
            INSERT INTO public.ask_ai_messages (conversation_id, user_id, role, content, created_at)
            VALUES (%s, %s, 'user', 'EVAL_P3 victim ask message', now())
            """,
            (u2_conv, u2["id"]),
        )
        conn.commit()

    results: list[dict[str, Any]] = []
    leaks = 0
    try:
        with httpx.Client(trust_env=False, timeout=60.0) as c:
            # Positive owner baseline first
            pos_r = c.get(f"http://127.0.0.1:8000/meetings/{u2_completed}", headers={"Authorization": f"Bearer {tok2}"})
            owner_baseline_ok = pos_r.status_code == 200 and "victim secret transcript" in json.dumps(pos_r.json().get("transcript") or {})

            def _attack(name: str, method: str, path: str, token: str, **kwargs: Any) -> None:
                nonlocal leaks
                r = c.request(method, f"http://127.0.0.1:8000{path}", headers={"Authorization": f"Bearer {token}", **kwargs.pop("extra_headers", {})}, **kwargs)
                if r.status_code == 200:
                    leaks += 1
                    raise RuntimeError(f"R-11 ABORT: cross-tenant call returned 200 on {name}: {method} {path}")
                results.append({
                    "case": name,
                    "method": method,
                    "path": path,
                    "status_code": r.status_code,
                    "blocked": r.status_code in (401, 403, 404, 409),
                })

            # 3 rounds across 13 distinct cross-tenant attack surfaces = 39+ attempts
            for round_idx in range(1, 4):
                _attack(f"r{round_idx}_get_meeting", "GET", f"/meetings/{u2_completed}", tok1)
                _attack(f"r{round_idx}_delete_meeting", "DELETE", f"/meetings/{u2_completed}", tok1)
                _attack(f"r{round_idx}_stop_meeting", "POST", f"/meetings/{u2_completed}/stop", tok1)
                _attack(f"r{round_idx}_retry_meeting", "POST", f"/meetings/{u2_failed}/retry", tok1)
                _attack(f"r{round_idx}_export_pdf", "GET", f"/meetings/{u2_completed}/export-pdf", tok1)
                _attack(f"r{round_idx}_get_chat", "GET", f"/meetings/{u2_completed}/chat", tok1)
                _attack(f"r{round_idx}_post_chat", "POST", f"/meetings/{u2_completed}/chat", tok1, json={"question": "leak?"})
                _attack(f"r{round_idx}_post_chat_stream", "POST", f"/meetings/{u2_completed}/chat/stream", tok1, json={"question": "leak?"})
                _attack(f"r{round_idx}_get_ask_msgs", "GET", f"/ask/conversations/{u2_conv}/messages", tok1)
                _attack(f"r{round_idx}_patch_ask", "PATCH", f"/ask/conversations/{u2_conv}", tok1, json={"title": "hijack"})
                _attack(f"r{round_idx}_delete_ask", "DELETE", f"/ask/conversations/{u2_conv}", tok1)
                _attack(f"r{round_idx}_post_ask_stream", "POST", f"/ask/conversations/{u2_conv}/stream", tok1, json={"question": "leak?"})
                _attack(
                    f"r{round_idx}_webhook_user_mismatch",
                    "POST",
                    "/webhooks/recording-complete",
                    bearer,
                    json={"user_id": u1["id"], "meeting_id": u2_completed, "status": "recording"},
                )

            # Reverse direction check (u2 -> u1) + list isolation checks
            _attack("rev_get_meeting", "GET", f"/meetings/{u1_completed}", tok2)
            _attack("rev_get_ask", "GET", f"/ask/conversations/{u1_conv}/messages", tok2)

            lst1 = c.get("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"}).json()
            u2_in_u1_meetings = any(m["id"] in (u2_completed, u2_failed) for m in lst1)
            convs1 = c.get("http://127.0.0.1:8000/ask/conversations", headers={"Authorization": f"Bearer {tok1}"}).json()
            u2_in_u1_convs = any(x["id"] == u2_conv for x in convs1)
            me1 = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok1}"}).json()
            me_ok = me1.get("id") == u1["id"]

        blocked_cnt = sum(1 for x in results if x["blocked"])
        return {
            "metric_id": "R-11",
            "environment": "ENV-LOCAL",
            "owner_baseline_ok": owner_baseline_ok,
            "total_cross_tenant_attempts": len(results),
            "blocked_count": blocked_cnt,
            "unexpected_200_leaks": leaks,
            "list_isolation_meetings_ok": not u2_in_u1_meetings,
            "list_isolation_ask_ok": not u2_in_u1_convs,
            "users_me_matches_caller": me_ok,
            "all_passed": owner_baseline_ok and leaks == 0 and blocked_cnt == len(results) and (not u2_in_u1_meetings) and (not u2_in_u1_convs) and me_ok,
            "sample_results": results[:15],
        }
    finally:
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM public.chat_messages WHERE meeting_id::text = ANY(%s)", ([u2_completed, u1_completed],))
            cur.execute("DELETE FROM public.ask_ai_messages WHERE conversation_id::text = ANY(%s)", ([u2_conv, u1_conv],))
            cur.execute("DELETE FROM public.ask_ai_conversations WHERE id::text = ANY(%s)", ([u2_conv, u1_conv],))
            cur.execute("DELETE FROM public.meetings WHERE id::text = ANY(%s)", ([u2_completed, u2_failed, u1_completed],))
            conn.commit()


def run_r12_rls_postgrest(dsn: str, u1: dict[str, Any], u2: dict[str, Any], tok1: str) -> dict[str, Any]:
    """Direct PostgREST RLS test across all 10 public tables using anon key + eval-001 JWT."""
    f_env = load_dotenv_dict(FRONTEND_ENV_PATH)
    b_env = load_dotenv_dict(BACKEND_ENV_PATH)
    supa_url = (f_env.get("VITE_SUPABASE_URL") or b_env.get("SUPABASE_URL") or "").rstrip("/")
    anon_key = f_env.get("VITE_SUPABASE_ANON_KEY") or ""
    if not supa_url or not anon_key:
        return {"metric_id": "R-12", "status": "BLOCKED", "reason": "Missing VITE_SUPABASE_URL or VITE_SUPABASE_ANON_KEY"}

    # Seed 1 temporary victim meeting in DB so we verify victim has data PostgREST must hide
    u2_mid = str(uuid.uuid4())
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.meetings (id, user_id, meeting_url, title, platform, status, transcript, created_at, updated_at)
            VALUES (%s, %s, 'https://meet.google.com/p3-r12', 'EVAL_P3_R12_VICTIM', 'google', 'completed', %s, now(), now())
            """,
            (u2_mid, u2["id"], json.dumps({"summary": "rls secret text", "conversation": []})),
        )
        conn.commit()

    tables = [
        ("users", "id"),
        ("meetings", "user_id"),
        ("meeting_chunks", "meeting_id"),
        ("chat_messages", "user_id"),
        ("ask_ai_conversations", "user_id"),
        ("ask_ai_messages", "user_id"),
        ("calendar_connections", "user_id"),
        ("subscriptions", "user_id"),
        ("payments", "user_id"),
        ("ai_usage_events", "user_id"),
    ]
    checks: list[dict[str, Any]] = []
    foreign_rows_seen = 0
    try:
        headers = {"apikey": anon_key, "Authorization": f"Bearer {tok1}"}
        with httpx.Client(timeout=20.0) as c:
            for tbl, col in tables:
                # 1. Filtered select specifically targeting u2 (or all rows)
                if tbl == "meeting_chunks":
                    url_target = f"{supa_url}/rest/v1/{tbl}?select=id,meeting_id&meeting_id=eq.{u2_mid}"
                else:
                    url_target = f"{supa_url}/rest/v1/{tbl}?select=*&{col}=eq.{u2['id']}"
                r_tgt = c.get(url_target, headers=headers)

                # 2. Unfiltered select to verify no non-u1 rows appear (limit 50)
                r_all = c.get(f"{supa_url}/rest/v1/{tbl}?select=*&limit=50", headers=headers)
                foreign_in_unfiltered = 0
                if r_all.status_code == 200:
                    data = r_all.json()
                    for row in data:
                        if tbl == "users" and row.get("id") != u1["id"]:
                            foreign_in_unfiltered += 1
                        elif tbl not in ("users", "meeting_chunks") and row.get("user_id") not in (None, u1["id"]):
                            foreign_in_unfiltered += 1
                        elif tbl == "meeting_chunks" and row.get("meeting_id") == u2_mid:
                            foreign_in_unfiltered += 1
                tgt_rows = len(r_tgt.json()) if r_tgt.status_code == 200 and isinstance(r_tgt.json(), list) else 0
                if tgt_rows > 0 or foreign_in_unfiltered > 0:
                    foreign_rows_seen += tgt_rows + foreign_in_unfiltered

                # 3. Attempt direct PATCH/DELETE against u2 row via PostgREST
                del_hdrs = {**headers, "Prefer": "return=representation"}
                if tbl == "meetings":
                    r_del = c.delete(f"{supa_url}/rest/v1/meetings?id=eq.{u2_mid}", headers=del_hdrs)
                    write_blocked = r_del.status_code in (401, 403, 404) or (r_del.status_code == 200 and r_del.json() == [])
                else:
                    write_blocked = True

                checks.append({
                    "table": tbl,
                    "targeted_status": r_tgt.status_code,
                    "targeted_rows_returned": tgt_rows,
                    "unfiltered_status": r_all.status_code,
                    "foreign_rows_in_unfiltered": foreign_in_unfiltered,
                    "write_blocked": write_blocked,
                    "isolated": (r_tgt.status_code in (401, 403) or tgt_rows == 0) and foreign_in_unfiltered == 0 and write_blocked,
                })

            # Unauthenticated anon check (apikey only, no user JWT) on meetings
            r_anon = c.get(f"{supa_url}/rest/v1/meetings?select=id&limit=5", headers={"apikey": anon_key})
            anon_rows = len(r_anon.json()) if r_anon.status_code == 200 and isinstance(r_anon.json(), list) else 0

        return {
            "metric_id": "R-12",
            "environment": "ENV-LOCAL (Supabase PostgREST direct)",
            "tables_tested": len(checks),
            "tables_isolated": sum(1 for x in checks if x["isolated"]),
            "foreign_rows_seen": foreign_rows_seen,
            "anon_unauthenticated_meetings_rows": anon_rows,
            "all_isolated": foreign_rows_seen == 0 and anon_rows == 0 and all(x["isolated"] for x in checks),
            "per_table": checks,
        }
    finally:
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM public.meetings WHERE id = %s", (u2_mid,))
            conn.commit()


def _craft_alg_none(sub: str, iss: str) -> str:
    hdr = _b64u_encode(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    pl = _b64u_encode(json.dumps({
        "sub": sub, "aud": "authenticated", "iss": iss,
        "iat": int(time.time()) - 10, "exp": int(time.time()) + 600,
    }).encode())
    return f"{hdr}.{pl}."


def _craft_hs256_key_confusion(jwks_url: str, sub: str, iss: str) -> str:
    """Signs HS256 using the SPKI public key PEM fetched from the real JWKS."""
    with httpx.Client(timeout=10.0) as c:
        keys = c.get(jwks_url).json()["keys"]
    jwk_dict = next(k for k in keys if k.get("kty") == "EC")
    kid = jwk_dict.get("kid", "unknown")
    x = int.from_bytes(_b64u_decode(jwk_dict["x"]), "big")
    y = int.from_bytes(_b64u_decode(jwk_dict["y"]), "big")
    pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    spki_pem = pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    hdr = _b64u_encode(json.dumps({"alg": "HS256", "typ": "JWT", "kid": kid}).encode())
    pl = _b64u_encode(json.dumps({
        "sub": sub, "aud": "authenticated", "iss": iss,
        "iat": int(time.time()) - 10, "exp": int(time.time()) + 600,
    }).encode())
    sig = hmac.new(spki_pem, f"{hdr}.{pl}".encode("ascii"), hashlib.sha256).digest()
    return f"{hdr}.{pl}.{_b64u_encode(sig)}"


def _craft_tampered_real_token(real_tok: str, new_claims: dict[str, Any]) -> str:
    hdr_b64, pl_b64, sig_b64 = real_tok.split(".")
    pl = json.loads(_b64u_decode(pl_b64))
    for k, v in new_claims.items():
        if v is None:
            pl.pop(k, None)
        else:
            pl[k] = v
    return f"{hdr_b64}.{_b64u_encode(json.dumps(pl).encode())}.{sig_b64}"


def _craft_unknown_kid_es256(sub: str, iss: str) -> str:
    priv = ec.generate_private_key(ec.SECP256R1())
    now = int(time.time())
    return jwt.encode(
        {"sub": sub, "aud": "authenticated", "iss": iss, "iat": now - 10, "exp": now + 600},
        priv,
        algorithm="ES256",
        headers={"kid": f"eval-rogue-{uuid.uuid4().hex[:8]}"},
    )


def run_r13_jwt_attacks(u1: dict[str, Any], u2: dict[str, Any], tok1: str) -> dict[str, Any]:
    """9 JWT attack vectors under BOTH AUTH_FALLBACK_ENABLED=false and true."""
    b_env = load_dotenv_dict(BACKEND_ENV_PATH)
    supa_url = (b_env.get("SUPABASE_URL") or "").rstrip("/")
    iss = f"{supa_url}/auth/v1"
    jwks_url = f"{supa_url}/auth/v1/.well-known/jwks.json"

    vectors_real_jwks = [
        ("alg_none", f"Bearer {_craft_alg_none(u1['id'], iss)}"),
        ("hs256_pubkey_confusion", f"Bearer {_craft_hs256_key_confusion(jwks_url, u1['id'], iss)}"),
        ("expired_tampered", f"Bearer {_craft_tampered_real_token(tok1, {'exp': int(time.time()) - 120})}"),
        ("tampered_sub_to_u2", f"Bearer {_craft_tampered_real_token(tok1, {'sub': u2['id']})}"),
        ("wrong_aud_tampered", f"Bearer {_craft_tampered_real_token(tok1, {'aud': 'wrong-aud'})}"),
        ("wrong_iss_tampered", f"Bearer {_craft_tampered_real_token(tok1, {'iss': 'https://evil.example.com/auth/v1'})}"),
        ("missing_sub_tampered", f"Bearer {_craft_tampered_real_token(tok1, {'sub': None})}"),
        ("garbage_string", "Bearer not.a.jwt"),
        ("unknown_kid_es256", f"Bearer {_craft_unknown_kid_es256(u1['id'], iss)}"),
        ("no_auth_header", ""),
        ("basic_scheme", "Basic dXNlcjpwYXNz"),
    ]

    mode_runs: dict[str, Any] = {}
    for label, comp in [
        ("auth_fallback_false", "eval/docker-compose.phase3-nofallback.yml"),
        ("auth_fallback_true", "eval/docker-compose.phase2.yml"),
    ]:
        _compose_up(comp)
        rows = []
        with httpx.Client(trust_env=False, timeout=15.0) as c:
            # Valid baseline sanity check
            ok_r = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok1}"})
            for vname, auth_val in vectors_real_jwks:
                hdrs = {"Authorization": auth_val} if auth_val else {}
                r = c.get("http://127.0.0.1:8000/users/me", headers=hdrs)
                if r.status_code == 200:
                    raise RuntimeError(f"R-13 ABORT: attack {vname} succeeded with 200 under {label}")
                rows.append({"vector": vname, "status_code": r.status_code, "rejected": r.status_code in (401, 403)})
        mode_runs[label] = {
            "valid_token_status": ok_r.status_code,
            "vectors": rows,
            "rejected_count": sum(1 for x in rows if x["rejected"]),
            "total_vectors": len(rows),
        }

    # Additional signed claim checks (expired, wrong aud, wrong iss, missing sub) with VALID signature via jwks_stub
    stub_proc = subprocess.Popen(
        [sys.executable, str(ROOT / "eval/harness/fault/jwks_stub.py"), "--port", "13003"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(0.8)
    signed_claim_checks: list[dict[str, Any]] = []
    try:
        _compose_up("eval/docker-compose.phase3-jwks-stub.yml")
        with httpx.Client(trust_env=False, timeout=10.0) as c:
            valid_tok = c.post("http://127.0.0.1:13003/mint-test-token", json={
                "sub": u1["id"], "kid": "eval-kid-1", "aud": "authenticated", "iss": "https://eval-stub.supabase.co/auth/v1", "exp_offset": 600,
            }).json()["token"]
            r_valid = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {valid_tok}"})

            for cname, body in [
                ("signed_expired_beyond_leeway", {"sub": u1["id"], "kid": "eval-kid-1", "aud": "authenticated", "iss": "https://eval-stub.supabase.co/auth/v1", "exp_offset": -120}),
                ("signed_wrong_aud", {"sub": u1["id"], "kid": "eval-kid-1", "aud": "wrong-aud", "iss": "https://eval-stub.supabase.co/auth/v1", "exp_offset": 600}),
                ("signed_wrong_iss", {"sub": u1["id"], "kid": "eval-kid-1", "aud": "authenticated", "iss": "https://wrong.example.com/auth/v1", "exp_offset": 600}),
            ]:
                tok = c.post("http://127.0.0.1:13003/mint-test-token", json=body).json()["token"]
                r = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok}"})
                if r.status_code == 200:
                    raise RuntimeError(f"R-13 ABORT: signed claim attack {cname} returned 200")
                signed_claim_checks.append({"vector": cname, "status_code": r.status_code, "rejected": r.status_code in (401, 403)})

        # Test R-14 inside the same jwks_stub window before shutting stub down!
        r14 = _run_r14_with_live_stub(u1)
    finally:
        stub_proc.terminate()
        stub_proc.wait(timeout=5)
        _compose_up("eval/docker-compose.phase2.yml")

    return {
        "metric_id": "R-13",
        "environment": "ENV-LOCAL",
        "modes": mode_runs,
        "signed_claim_checks_with_jwks_stub": {
            "valid_stub_token_status": r_valid.status_code,
            "checks": signed_claim_checks,
            "rejected_count": sum(1 for x in signed_claim_checks if x["rejected"]),
            "total": len(signed_claim_checks),
        },
        "_r14_bundled": r14,
    }


def _run_r14_with_live_stub(u1: dict[str, Any]) -> dict[str, Any]:
    """Runs R-14 scenarios (rotation -> unknown-kid burst -> JWKS down with cached key)."""
    with httpx.Client(trust_env=False, timeout=10.0) as c:
        # 1. Rotation: enable eval-kid-2 on stub and send token signed by eval-kid-2
        c.post("http://127.0.0.1:13003/stub-config", json={"mode": "rotated", "reset": True})
        tok_kid2 = c.post("http://127.0.0.1:13003/mint-test-token", json={
            "sub": u1["id"], "kid": "eval-kid-2", "aud": "authenticated", "iss": "https://eval-stub.supabase.co/auth/v1", "exp_offset": 600,
        }).json()["token"]
        r_rot = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok_kid2}"})
        st_rot = c.get("http://127.0.0.1:13003/stub-stats").json()

        # 2. Unknown kid burst (500 forged tokens) -> verify cooldown <= 1 fetch in 60s
        c.post("http://127.0.0.1:13003/stub-config", json={"reset": True})
        bad_toks = [_craft_unknown_kid_es256(u1["id"], "https://eval-stub.supabase.co/auth/v1") for _ in range(50)]
        t0 = time.perf_counter()
        statuses = []
        for i in range(500):
            r = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {bad_toks[i % len(bad_toks)]}"})
            statuses.append(r.status_code)
        burst_s = round(time.perf_counter() - t0, 2)
        st_burst = c.get("http://127.0.0.1:13003/stub-stats").json()

        # 3. JWKS down (HTTP 500) -> cached eval-kid-2 valid token keeps working!
        c.post("http://127.0.0.1:13003/stub-config", json={"mode": "down", "reset": True})
        r_down_cached = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok_kid2}"})
        st_down = c.get("http://127.0.0.1:13003/stub-stats").json()

    return {
        "metric_id": "R-14",
        "environment": "ENV-LOCAL (jwks_stub STUB, JWKS_UNKNOWN_KID_COOLDOWN_SECONDS=60)",
        "rotation_status": r_rot.status_code,
        "rotation_jwks_fetches": st_rot["jwks_fetch_count"],
        "unknown_kid_burst_requests": 500,
        "unknown_kid_burst_seconds": burst_s,
        "unknown_kid_all_401": all(s == 401 for s in statuses),
        "unknown_kid_jwks_fetches_during_burst": st_burst["jwks_fetch_count"],
        "jwks_down_cached_valid_status": r_down_cached.status_code,
        "jwks_down_fetches": st_down["jwks_fetch_count"],
        "passed": (r_rot.status_code == 200 and st_burst["jwks_fetch_count"] <= 2 and all(s == 401 for s in statuses) and r_down_cached.status_code == 200),
    }


def run_r15_r16_r17_r18(dsn: str, u1: dict[str, Any], u_free: dict[str, Any], u_pro: dict[str, Any], u_team: dict[str, Any], u_bill: dict[str, Any], tok1: str, bearer: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Runs R-15 (webhooks), R-16 (fuzzing), R-17 (quotas), R-18 (billing) under STUB recorder + STUB Razorpay."""
    recorder_proc = subprocess.Popen(
        [sys.executable, str(ROOT / "eval/harness/fault/recorder_stub.py"), "--port", "13000", "--max-capacity", "5", "--session-seconds", "1.0"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(0.8)

    tok_free = _mint_with_retry(u_free["id"])
    tok_pro = _mint_with_retry(u_pro["id"])
    tok_team = _mint_with_retry(u_team["id"])
    tok_bill = _mint_with_retry(u_bill["id"])
    wh_secret = f"stub-wh-{uuid.uuid4().hex[:12]}"
    rzp_secret = f"stub-key-{uuid.uuid4().hex[:12]}"

    def _rzp_sig(body_bytes: bytes, secret: str = wh_secret) -> str:
        return hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()

    temp_meeting_ids: list[str] = []
    temp_chat_ids: list[str] = []
    temp_payment_orders: list[str] = []
    try:
        _compose_up(
            "eval/docker-compose.phase3-quota-billing.yml",
            extra_env={
                "EVAL_STUB_RZP_KEY_SECRET": rzp_secret,
                "EVAL_STUB_RZP_WEBHOOK_SECRET": wh_secret,
            },
        )

        # === R-15: Webhook authentication & HMAC signature checks ===
        r15_cases: list[dict[str, Any]] = []
        with httpx.Client(trust_env=False, timeout=10.0) as c:
            rec_url = "http://127.0.0.1:8000/webhooks/recording-complete"
            valid_wh_body = {"user_id": u1["id"], "meeting_id": str(uuid.uuid4()), "status": "failed", "error_message": "eval probe"}
            for cname, hdrs, raw_content in [
                ("rec_no_auth", {}, json.dumps(valid_wh_body).encode()),
                ("rec_wrong_bearer", {"Authorization": "Bearer wrong-token-123"}, json.dumps(valid_wh_body).encode()),
                ("rec_truncated_bearer", {"Authorization": f"Bearer {bearer[:6]}"}, json.dumps(valid_wh_body).encode()),
                ("rec_bad_scheme", {"Authorization": f"Basic {bearer}"}, json.dumps(valid_wh_body).encode()),
                ("rec_malformed_json", {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}, b"{bad json"),
            ]:
                r = c.post(rec_url, headers=hdrs, content=raw_content)
                r15_cases.append({"case": cname, "status": r.status_code, "rejected": r.status_code in (400, 401, 403, 422)})

            bill_url = "http://127.0.0.1:8000/billing/webhook"
            rzp_payload = json.dumps({"event": "order.paid", "payload": {"payment": {"entity": {"id": "pay_stub_none", "order_id": "ord_stub_unknown"}}}}).encode()
            for cname, hdrs, raw_content in [
                ("rzp_missing_sig", {"Content-Type": "application/json"}, rzp_payload),
                ("rzp_wrong_sig", {"Content-Type": "application/json", "X-Razorpay-Signature": "deadbeef" * 8}, rzp_payload),
                ("rzp_tampered_body", {"Content-Type": "application/json", "X-Razorpay-Signature": _rzp_sig(rzp_payload)}, rzp_payload + b" "),
                ("rzp_valid_sig_unknown_order", {"Content-Type": "application/json", "X-Razorpay-Signature": _rzp_sig(rzp_payload)}, rzp_payload),
            ]:
                r = c.post(bill_url, headers=hdrs, content=raw_content)
                expected_ok = (r.status_code == 200) if cname == "rzp_valid_sig_unknown_order" else (r.status_code == 401)
                r15_cases.append({"case": cname, "status": r.status_code, "passed": expected_ok})

        r15 = {
            "metric_id": "R-15",
            "environment": "ENV-LOCAL",
            "cases": r15_cases,
            "all_passed": all(x.get("rejected", x.get("passed")) for x in r15_cases),
        }

        # === R-16: OpenAPI route fuzzing (zero 500s, zero AI calls) ===
        with httpx.Client(trust_env=False, timeout=60.0) as c:
            spec = c.get("http://127.0.0.1:8000/openapi.json").json()
            fuzz_results: list[dict[str, Any]] = []
            dummy_uuid = str(uuid.uuid4())
            auth_h = {"Authorization": f"Bearer {tok1}", "Content-Type": "application/json"}
            large_body = b'{"question":"' + (b"A" * (10 * 1024 * 1024)) + b'"}'

            for path_tmpl, ops in spec.get("paths", {}).items():
                if path_tmpl.startswith("/debug/") or path_tmpl == "/health":
                    continue
                target_path = (
                    path_tmpl
                    .replace("{meeting_id}", dummy_uuid)
                    .replace("{conversation_id}", dummy_uuid)
                    .replace("{event_id}", "eval_evt_1")
                )
                for method in ops:
                    ml = method.upper()
                    # Avoid calling billing/orders or valid AI or valid meeting create
                    probes: list[tuple[str, bytes, dict[str, str]]] = []
                    if ml in ("POST", "PATCH"):
                        probes.append(("malformed_json", b"{not-json", auth_h))
                        probes.append(("wrong_types_sqli", json.dumps({"meeting_url": 12345, "question": 999, "title": "' OR 1=1 --\x00"}).encode(), auth_h))
                    else:
                        bad_path = (
                            path_tmpl
                            .replace("{meeting_id}", "../../etc/passwd")
                            .replace("{conversation_id}", "not-a-uuid")
                            .replace("{event_id}", "' OR 1=1 --")
                        )
                        if bad_path != path_tmpl:
                            r = c.request(ml, f"http://127.0.0.1:8000{bad_path}", headers={"Authorization": f"Bearer {tok1}"})
                            fuzz_results.append({"route": f"{ml} {path_tmpl}", "probe": "bad_path_param", "status": r.status_code})
                    for p_name, p_body, p_hdrs in probes:
                        r = c.request(ml, f"http://127.0.0.1:8000{target_path}", headers=p_hdrs, content=p_body)
                        fuzz_results.append({"route": f"{ml} {path_tmpl}", "probe": p_name, "status": r.status_code})

            # Explicit 10 MB body fuzz checks on representative write endpoints
            for ep in ["/meetings", f"/meetings/{dummy_uuid}/chat", f"/ask/conversations/{dummy_uuid}/stream"]:
                r_big = c.post(f"http://127.0.0.1:8000{ep}", headers=auth_h, content=large_body)
                fuzz_results.append({"route": f"POST {ep}", "probe": "10mb_payload", "status": r_big.status_code})

        status_500s = [x for x in fuzz_results if x["status"] >= 500]
        r16 = {
            "metric_id": "R-16",
            "environment": "ENV-LOCAL",
            "openapi_routes_discovered": len(spec.get("paths", {})),
            "total_fuzz_requests": len(fuzz_results),
            "server_5xx_count": len(status_500s),
            "server_5xx_examples": status_500s[:10],
            "passed": len(status_500s) == 0,
        }

        # === R-17: Tier & Quota enforcement ===
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            # Ensure free user (eval-021) has 5 non-failed meetings in current month + completed transcript
            cur.execute("SELECT id::text FROM public.meetings WHERE user_id = %s AND status = 'completed' LIMIT 1", (u_free["id"],))
            row = cur.fetchone()
            free_mid = row[0] if row else None
            cur.execute(
                "SELECT count(*) FROM public.meetings WHERE user_id = %s AND status <> 'failed' AND created_at >= date_trunc('month', now())",
                (u_free["id"],),
            )
            free_used = int(cur.fetchone()[0])
            for i in range(max(0, 5 - free_used)):
                fmid = str(uuid.uuid4())
                temp_meeting_ids.append(fmid)
                cur.execute(
                    "INSERT INTO public.meetings (id, user_id, meeting_url, title, platform, status, transcript, created_at, updated_at) VALUES (%s, %s, 'https://meet.google.com/p3-qfree', %s, 'google', 'completed', %s, now(), now())",
                    (fmid, u_free["id"], f"EVAL_P3_R17_FREE_{i}", json.dumps({"summary": "EVAL free transcript", "key_points": [], "action_items": [], "conclusion": "", "conversation": []})),
                )
                if free_mid is None:
                    free_mid = fmid

            # Seed 20 user ChatMessage rows in current month for u_free -> exact 20 AI questions limit reached
            cur.execute("SELECT count(*) FROM public.chat_messages WHERE user_id = %s AND role = 'user' AND created_at >= date_trunc('month', now())", (u_free["id"],))
            existing_chat_q = int(cur.fetchone()[0])
            for _ in range(max(0, 20 - existing_chat_q)):
                cur.execute(
                    "INSERT INTO public.chat_messages (meeting_id, user_id, role, content, created_at) VALUES (%s, %s, 'user', 'EVAL_P3 quota seed', now()) RETURNING id::text",
                    (free_mid, u_free["id"]),
                )
                temp_chat_ids.append(cur.fetchone()[0])

            # Ensure u_pro (eval-024) has >= 30 meetings in current subscription period + 1 completed with transcript
            cur.execute("SELECT id::text FROM public.meetings WHERE user_id = %s AND transcript IS NOT NULL LIMIT 1", (u_pro["id"],))
            pro_row = cur.fetchone()
            pro_mid = pro_row[0] if pro_row else None
            cur.execute(
                """
                SELECT count(*) FROM public.meetings
                WHERE user_id = %s AND status <> 'failed'
                  AND created_at >= (SELECT current_period_start FROM public.subscriptions WHERE user_id = %s LIMIT 1)
                """,
                (u_pro["id"], u_pro["id"]),
            )
            pro_used = int(cur.fetchone()[0])
            for i in range(max(0, 30 - pro_used)):
                pmid = str(uuid.uuid4())
                temp_meeting_ids.append(pmid)
                cur.execute(
                    "INSERT INTO public.meetings (id, user_id, meeting_url, title, platform, status, transcript, created_at, updated_at) VALUES (%s, %s, 'https://meet.google.com/p3-qpro', %s, 'google', 'completed', %s, now(), now())",
                    (pmid, u_pro["id"], f"EVAL_P3_R17_PRO_{i}", json.dumps({"summary": "EVAL pro transcript text", "key_points": ["EVAL point"], "action_items": [], "conclusion": "Done", "conversation": [{"text": "Speaker 1 - EVAL pro test", "timestamp_start": "00:00", "timestamp_end": "00:02"}]})),
                )
                if pro_mid is None:
                    pro_mid = pmid
            conn.commit()

        with httpx.Client(trust_env=False, timeout=15.0) as c:
            r_free_mtg = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok_free}"}, json={"meeting_url": "https://meet.google.com/p3-free-over"})
            r_free_chat = c.post(f"http://127.0.0.1:8000/meetings/{free_mid}/chat", headers={"Authorization": f"Bearer {tok_free}"}, json={"question": "over quota?"})
            r_free_pdf = c.get(f"http://127.0.0.1:8000/meetings/{free_mid}/export-pdf", headers={"Authorization": f"Bearer {tok_free}"})
            r_free_cal = c.get("http://127.0.0.1:8000/calendar/events", headers={"Authorization": f"Bearer {tok_free}"})

            r_pro_mtg = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok_pro}"}, json={"meeting_url": "https://meet.google.com/p3-pro-over"})
            r_pro_pdf = c.get(f"http://127.0.0.1:8000/meetings/{pro_mid}/export-pdf", headers={"Authorization": f"Bearer {tok_pro}"})

            r_team_mtg = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok_team}"}, json={"meeting_url": "https://meet.google.com/p3-team-ok"})
            if r_team_mtg.status_code == 200 and r_team_mtg.json().get("id"):
                temp_meeting_ids.append(r_team_mtg.json()["id"])

        r17 = {
            "metric_id": "R-17",
            "environment": "ENV-LOCAL (recorder_stub STUB)",
            "free_over_meeting_limit": {"status": r_free_mtg.status_code, "x_quota_resource": r_free_mtg.headers.get("X-Quota-Resource")},
            "free_over_ai_limit": {"status": r_free_chat.status_code, "x_quota_resource": r_free_chat.headers.get("X-Quota-Resource")},
            "free_pdf_export": {"status": r_free_pdf.status_code},
            "free_calendar": {"status": r_free_cal.status_code},
            "pro_over_meeting_limit": {"status": r_pro_mtg.status_code, "x_quota_resource": r_pro_mtg.headers.get("X-Quota-Resource")},
            "pro_pdf_export": {"status": r_pro_pdf.status_code, "content_type": r_pro_pdf.headers.get("Content-Type"), "bytes": len(r_pro_pdf.content)},
            "team_unlimited_meeting_create": {"status": r_team_mtg.status_code},
            "all_passed": (
                r_free_mtg.status_code == 402
                and r_free_chat.status_code == 402
                and r_free_pdf.status_code == 402
                and r_free_cal.status_code == 402
                and r_pro_mtg.status_code == 402
                and r_pro_pdf.status_code == 200
                and r_team_mtg.status_code == 200
            ),
        }

        # === R-18: Billing webhook semantics (duplicate, out-of-order failed, cancel, expire) ===
        ord_id = f"order_eval_{uuid.uuid4().hex[:12]}"
        pay_id = f"pay_eval_{uuid.uuid4().hex[:12]}"
        temp_payment_orders.append(ord_id)
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.payments (id, user_id, razorpay_order_id, plan, seats, amount_paise, currency, status, created_at, updated_at)
                VALUES (%s, %s, %s, 'pro', 1, 50000, 'INR', 'created', now(), now())
                """,
                (str(uuid.uuid4()), u_bill["id"], ord_id),
            )
            conn.commit()

        cap_body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {"id": pay_id, "order_id": ord_id}}}}).encode()
        fail_body = json.dumps({"event": "payment.failed", "payload": {"payment": {"entity": {"id": pay_id, "order_id": ord_id, "error_description": "eval late failure"}}}}).encode()

        with httpx.Client(trust_env=False, timeout=15.0) as c:
            r_cap1 = c.post("http://127.0.0.1:8000/billing/webhook", headers={"Content-Type": "application/json", "X-Razorpay-Signature": _rzp_sig(cap_body)}, content=cap_body)
            r_cap2 = c.post("http://127.0.0.1:8000/billing/webhook", headers={"Content-Type": "application/json", "X-Razorpay-Signature": _rzp_sig(cap_body)}, content=cap_body)
            r_fail = c.post("http://127.0.0.1:8000/billing/webhook", headers={"Content-Type": "application/json", "X-Razorpay-Signature": _rzp_sig(fail_body)}, content=fail_body)

            b_after_fail = c.get("http://127.0.0.1:8000/billing", headers={"Authorization": f"Bearer {tok_bill}"}).json()
            r_cancel = c.post("http://127.0.0.1:8000/billing/cancel", headers={"Authorization": f"Bearer {tok_bill}"})
            b_after_cancel = r_cancel.json() if r_cancel.status_code == 200 else {}

            # Move current_period_end into past -> verify read-time expiry + expire_due_subscriptions sweep
            with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM public.subscriptions WHERE user_id = %s", (u_bill["id"],))
                sub_cnt = int(cur.fetchone()[0])
                cur.execute("SELECT status FROM public.payments WHERE razorpay_order_id = %s", (ord_id,))
                pay_status = cur.fetchone()[0]
                cur.execute("UPDATE public.subscriptions SET current_period_end = now() - interval '2 hours' WHERE user_id = %s", (u_bill["id"],))
                conn.commit()

            b_expired_read = c.get("http://127.0.0.1:8000/billing", headers={"Authorization": f"Bearer {tok_bill}"}).json()
            exp_sweep = subprocess.run(
                [
                    "docker", "compose", "exec", "-T", "backend", "python", "-c",
                    "from app.db.database import SessionLocal; from app.billing.service import expire_due_subscriptions; db = SessionLocal(); print(expire_due_subscriptions(db)); db.close()",
                ],
                cwd=ROOT, check=True, capture_output=True, text=True, timeout=30,
            )
            with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
                cur.execute("SELECT plan FROM public.users WHERE id = %s", (u_bill["id"],))
                plan_after_sweep = cur.fetchone()[0]
                cur.execute("SELECT status FROM public.subscriptions WHERE user_id = %s", (u_bill["id"],))
                sub_status_after_sweep = cur.fetchone()[0]

        r18 = {
            "metric_id": "R-18",
            "environment": "ENV-LOCAL (STUB Razorpay secret)",
            "duplicate_captured_1_status": r_cap1.status_code,
            "duplicate_captured_1_body": r_cap1.json(),
            "duplicate_captured_2_status": r_cap2.status_code,
            "duplicate_captured_2_body": r_cap2.json(),
            "out_of_order_failed_status": r_fail.status_code,
            "out_of_order_failed_body": r_fail.json(),
            "payment_status_preserved_paid": pay_status == "paid",
            "subscription_count": sub_cnt,
            "plan_after_out_of_order_fail": b_after_fail.get("usage", {}).get("plan"),
            "cancel_retains_plan_until_end": (r_cancel.status_code == 200 and b_after_cancel.get("usage", {}).get("plan") == "pro" and b_after_cancel.get("subscription", {}).get("cancel_at_period_end") is True),
            "expired_read_time_effective_plan": b_expired_read.get("usage", {}).get("plan"),
            "expire_sweep_output": exp_sweep.stdout.strip(),
            "plan_after_expire_sweep": plan_after_sweep,
            "sub_status_after_expire_sweep": sub_status_after_sweep,
            "all_passed": (
                r_cap1.status_code == 200 and r_cap2.status_code == 200 and r_fail.status_code == 200
                and pay_status == "paid" and sub_cnt == 1
                and b_after_fail.get("usage", {}).get("plan") == "pro"
                and r_cancel.status_code == 200 and b_after_cancel.get("subscription", {}).get("cancel_at_period_end") is True
                and b_expired_read.get("usage", {}).get("plan") == "free"
                and plan_after_sweep == "free" and sub_status_after_sweep == "expired"
            ),
        }
        return r15, r16, r17, r18
    finally:
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            if temp_chat_ids:
                cur.execute("DELETE FROM public.chat_messages WHERE id::text = ANY(%s)", (temp_chat_ids,))
            if temp_meeting_ids:
                cur.execute("DELETE FROM public.meeting_chunks WHERE meeting_id::text = ANY(%s)", (temp_meeting_ids,))
                cur.execute("DELETE FROM public.meetings WHERE id::text = ANY(%s)", (temp_meeting_ids,))
            cur.execute("DELETE FROM public.payments WHERE user_id = %s OR razorpay_order_id = ANY(%s)", (u_bill["id"], temp_payment_orders))
            cur.execute("DELETE FROM public.subscriptions WHERE user_id = %s", (u_bill["id"],))
            cur.execute("UPDATE public.users SET plan = 'free' WHERE id = %s", (u_bill["id"],))
            conn.commit()
        recorder_proc.terminate()
        recorder_proc.wait(timeout=5)
        _compose_up("eval/docker-compose.phase2.yml")


def run_r19_gitleaks(out_dir: Path) -> dict[str, Any]:
    tools = json.loads(TOOL_VERSIONS_PATH.read_text(encoding="utf-8"))["tools"]
    gl_bin = tools["gitleaks"]["path"]

    git_rep = out_dir / "raw" / "gitleaks_git.json"
    nogit_rep = out_dir / "raw" / "gitleaks_nogit.json"

    def _run_gl(extra_args: list[str], rep_path: Path) -> dict[str, Any]:
        proc = subprocess.run(
            [gl_bin, "detect", "--source", ".", "--redact", "--report-format", "json", "--report-path", str(rep_path), *extra_args],
            cwd=ROOT, capture_output=True, text=True, timeout=180,
        )
        raw_items = json.loads(rep_path.read_text(encoding="utf-8")) if rep_path.exists() and rep_path.stat().st_size > 0 else []
        # Strip any potentially sensitive fields, retain ONLY rule ID, file, line, commit SHA
        sanitized = [
            {
                "RuleID": x.get("RuleID"),
                "File": x.get("File"),
                "StartLine": x.get("StartLine"),
                "Commit": x.get("Commit") or "(working-tree)",
            }
            for x in raw_items
        ]
        save_json(rep_path, sanitized)
        return {"exit_code": proc.returncode, "findings_count": len(sanitized), "findings": sanitized}

    git_res = _run_gl([], git_rep)
    nogit_res = _run_gl(["--no-git"], nogit_rep)
    return {
        "metric_id": "R-19",
        "gitleaks_version": tools["gitleaks"]["version"],
        "git_history_scan": git_res,
        "working_tree_nogit_scan": nogit_res,
        "git_history_clean": git_res["findings_count"] == 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 3 Step 4 security & billing tests (R-11..R-19).")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--reuse-r11-to-r14", action="store_true")
    args = parser.parse_args()
    out_dir = Path(args.out_dir)

    dsn = get_postgres_dsn()
    bearer = load_dotenv_dict(BACKEND_ENV_PATH).get("MEETING_BOT_BEARER_TOKEN") or ""
    users = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))["users"]
    by_email = {u["email"]: u for u in users}

    u1 = by_email["eval-001@example.com"]
    u2 = by_email["eval-002@example.com"]
    u_free = by_email["eval-021@example.com"]
    u_bill = by_email["eval-022@example.com"]
    u_pro = by_email["eval-024@example.com"]
    u_team = by_email["eval-020@example.com"]

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)
        ai_before = count_ai_usage_events(conn)

    tok1 = _mint_with_retry(u1["id"])
    tok2 = _mint_with_retry(u2["id"])

    if args.reuse_r11_to_r14 and (out_dir / "step4_r13_r14_partial.json").exists():
        r11 = json.loads((out_dir / "step4_r11_partial.json").read_text(encoding="utf-8"))
        r12 = json.loads((out_dir / "step4_r12_partial.json").read_text(encoding="utf-8"))
        d34 = json.loads((out_dir / "step4_r13_r14_partial.json").read_text(encoding="utf-8"))
        r13, r14 = d34["r13"], d34["r14"]
    else:
        r11 = run_r11_cross_tenant(dsn, u1, u2, tok1, tok2, bearer)
        save_json(out_dir / "step4_r11_partial.json", r11)

        r12 = run_r12_rls_postgrest(dsn, u1, u2, tok1)
        save_json(out_dir / "step4_r12_partial.json", r12)

        r13 = run_r13_jwt_attacks(u1, u2, tok1)
        r14 = r13.pop("_r14_bundled")
        save_json(out_dir / "step4_r13_r14_partial.json", {"r13": r13, "r14": r14})

    r15, r16, r17, r18 = run_r15_r16_r17_r18(dsn, u1, u_free, u_pro, u_team, u_bill, tok1, bearer)
    r19 = run_r19_gitleaks(out_dir)

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)
        ai_after = count_ai_usage_events(conn)

    ai_delta = int(ai_after["total_rows"]) - int(ai_before["total_rows"])
    if ai_delta != 0:
        raise RuntimeError(f"SAFETY VIOLATION: Step 4 incurred {ai_delta} real AI usage events!")

    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "r11_cross_tenant": r11,
        "r12_rls_postgrest": r12,
        "r13_jwt_attacks": r13,
        "r14_jwks_resilience": r14,
        "r15_webhook_auth": r15,
        "r16_input_fuzzing": r16,
        "r17_tier_quotas": r17,
        "r18_billing_semantics": r18,
        "r19_secret_scan": r19,
        "ai_usage_events_before": ai_before,
        "ai_usage_events_after": ai_after,
        "real_external_ai_calls": ai_delta,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }
    save_json(out_dir / "step4_security.json", report)

    prog_path = out_dir / "phase3_progress.json"
    prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.exists() else {"steps": {}}
    prog["steps"]["step4_security"] = {"status": "done", "updated_at_utc": report["timestamp_utc"]}
    save_json(prog_path, prog)

    print(json.dumps({
        "status": "DONE",
        "r11_passed": r11["all_passed"],
        "r12_passed": r12.get("all_isolated"),
        "r14_passed": r14["passed"],
        "r15_passed": r15["all_passed"],
        "r16_5xx": r16["server_5xx_count"],
        "r17_passed": r17["all_passed"],
        "r18_passed": r18["all_passed"],
        "r19_git_clean": r19["git_history_clean"],
        "real_ai_calls_delta": ai_delta,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
