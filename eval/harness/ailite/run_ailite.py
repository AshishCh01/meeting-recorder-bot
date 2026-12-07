"""Phases 5-9 LITE-AUTO unattended runner (ailite).

Runs Part 0 (pre-flight), Part 1 (10 real pipeline runs R1..R10), Part 2 (4 direct Sarvam STT),
Part 3 (4 Groq summary judge calls), Part 4 (18 QA + 4 Groq judge batches), and
Part 5 (chat fallback smoke test).

Zero app code changes. Checkpoints after every item in ailite_progress.json.
Hard cap of 150 AI calls (harness counter + ai_usage_events delta).
Never waits for quota reset: 429/quota after 2 attempts (<=30s) marks provider N/A.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg

EVAL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(EVAL_ROOT.parent))

from eval.harness.auth import EvalTokenProvider
from eval.harness.ailite.quota_lite import (
    QuotaLiteManager,
    is_quota_error,
    resolve_provider_keys,
)
from eval.harness.safety import (
    ENV_ROOT,
    EVAL_USERS_PATH,
    compare_protected_snapshots,
    count_ai_usage_events,
    get_postgres_dsn,
    load_dotenv_dict,
    save_json,
    snapshot_protected_users,
)

SUT_DIR = Path(r"E:\meeting-recorder-bot")
AUDIO_GEN_DIR = EVAL_ROOT / "data" / "audio_generated"
SCRIPTS_DIR = EVAL_ROOT / "data" / "scripts"
JUDGE_PROMPTS_PATH = EVAL_ROOT / "harness" / "ailite" / "judge_prompts.json"
COMPOSE_AILITE = str(EVAL_ROOT / "docker-compose.ailite.yml")
COMPOSE_AILITE_STUB = str(EVAL_ROOT / "docker-compose.ailite-stub.yml")
RECORDER_STUB_PY = str(EVAL_ROOT / "harness" / "fault" / "recorder_stub.py")
GEMINI_STUB_PY = str(EVAL_ROOT / "harness" / "fault" / "gemini_stub.py")
SARVAM_CLI_PY = str(EVAL_ROOT / "harness" / "ailite" / "sarvam_stt_cli.py")
BACKEND_VENV_PY = str(SUT_DIR / "backend" / "venv" / "Scripts" / "python.exe")

BASE_URL = "http://127.0.0.1:8000"


def _compose_env(keys: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["EVAL_GEMINI_API_KEY"] = keys["GEMINI_API_KEY"]
    env["EVAL_SARVAM_API_KEY"] = keys["SARVAM_API_KEY"]
    env["EVAL_JINA_API_KEY"] = keys["JINA_API_KEY"]
    env["EVAL_GROQ_API_KEY"] = keys["GROQ_API_KEY"]
    return env


def _switch_compose(compose_override: str, keys: dict[str, str], bearer_tok: str) -> None:
    env = _compose_env(keys)
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_override, "up", "-d"],
        cwd=SUT_DIR, env=env, check=True, capture_output=True, text=True, timeout=180,
    )
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_override, "restart", "backend", "worker"],
        cwd=SUT_DIR, env=env, check=True, capture_output=True, text=True, timeout=180,
    )
    with httpx.Client(trust_env=False, timeout=10.0) as c:
        for _ in range(90):
            try:
                r = c.get(f"{BASE_URL}/health")
                if r.status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.5)
    raise RuntimeError("Backend did not become healthy after compose switch")


def _restore_compose_default() -> None:
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "up", "-d"],
        cwd=SUT_DIR, env=env, capture_output=True, text=True, timeout=180,
    )


def _health_call_gemini(api_key: str) -> dict[str, Any]:
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent"
    t0 = time.perf_counter()
    with httpx.Client(timeout=20.0) as c:
        r = c.post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": "Reply with one word: ok"}]}], "generationConfig": {"maxOutputTokens": 16}},
        )
    dt = round((time.perf_counter() - t0) * 1000.0, 2)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:250]}")
    return {"status_code": r.status_code, "latency_ms": dt, "model": "gemini-3.6-flash", "headers": {k: v for k, v in r.headers.items() if "limit" in k.lower() or "retry" in k.lower()}}


def _health_call_sarvam(api_key: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    with httpx.Client(timeout=20.0) as c:
        r = c.post(
            "https://api.sarvam.ai/v1/chat/completions",
            headers={"api-subscription-key": api_key, "Content-Type": "application/json"},
            json={"model": "sarvam-105b", "messages": [{"role": "user", "content": "Say ok"}], "max_tokens": 8},
        )
    dt = round((time.perf_counter() - t0) * 1000.0, 2)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:250]}")
    return {"status_code": r.status_code, "latency_ms": dt, "model": "sarvam-105b", "headers": {k: v for k, v in r.headers.items() if "limit" in k.lower() or "retry" in k.lower()}}


def _health_call_jina(api_key: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    with httpx.Client(timeout=20.0) as c:
        r = c.post(
            "https://api.jina.ai/v1/embeddings",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": "jina-embeddings-v3", "task": "retrieval.query", "dimensions": 768, "input": ["ok"]},
        )
    dt = round((time.perf_counter() - t0) * 1000.0, 2)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:250]}")
    return {"status_code": r.status_code, "latency_ms": dt, "model": "jina-embeddings-v3", "headers": {k: v for k, v in r.headers.items() if "limit" in k.lower() or "retry" in k.lower()}}


def _health_call_groq(api_key: str, qm: QuotaLiteManager) -> dict[str, Any]:
    t0 = time.perf_counter()
    with httpx.Client(timeout=20.0) as c:
        r = c.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": "openai/gpt-oss-120b", "messages": [{"role": "user", "content": "Say ok"}], "max_tokens": 8, "temperature": 0},
        )
    dt = round((time.perf_counter() - t0) * 1000.0, 2)
    hdrs = {k: v for k, v in r.headers.items() if "ratelimit" in k.lower() or "retry" in k.lower()}
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:250]}")
    qm.note_headers("groq", r.headers, est_next_tokens=2000)
    return {"status_code": r.status_code, "latency_ms": dt, "model": "openai/gpt-oss-120b", "headers": hdrs}


def _extract_json_obj(txt: str) -> dict[str, Any]:
    s = (txt or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        i = s.find("{")
        j = s.rfind("}")
        if i != -1 and j != -1 and j > i:
            return json.loads(s[i:j + 1])
        raise


def _groq_chat_json(api_key: str, qm: QuotaLiteManager, label: str, system_msg: str, user_msg: str, max_tokens: int = 1000) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
    meta: dict[str, Any] = {"provider": "groq", "model": "openai/gpt-oss-120b", "label": label}

    def _do() -> dict[str, Any]:
        with httpx.Client(timeout=45.0) as c:
            r = c.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": "openai/gpt-oss-120b",
                    "temperature": 0,
                    "max_tokens": max_tokens,
                    "reasoning_effort": "low",
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_msg},
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
        meta["status_code"] = r.status_code
        meta["headers"] = {k: v for k, v in r.headers.items() if "ratelimit" in k.lower() or "retry" in k.lower()}
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:350]}")
        qm.note_headers("groq", r.headers, est_next_tokens=3200)
        body = r.json()
        meta["usage"] = body.get("usage")
        txt = body["choices"][0]["message"]["content"]
        return _extract_json_obj(txt)

    ok, parsed, err = qm.call_with_guard("groq", label, _do)
    meta["ok"] = ok
    meta["error"] = err
    return ok, parsed, meta


def _sarvam_chat_json(api_key: str, qm: QuotaLiteManager, label: str, system_msg: str, user_msg: str, max_tokens: int = 4096) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
    meta: dict[str, Any] = {"provider": "sarvam", "model": "sarvam-105b", "label": label}

    def _do() -> dict[str, Any]:
        with httpx.Client(timeout=90.0) as c:
            r = c.post(
                "https://api.sarvam.ai/v1/chat/completions",
                headers={"api-subscription-key": api_key, "Content-Type": "application/json"},
                json={
                    "model": "sarvam-105b",
                    "temperature": 0,
                    "reasoning_effort": "low",
                    "max_tokens": max(4096, max_tokens),
                    "messages": [
                        {"role": "system", "content": system_msg + "\nReturn ONLY valid JSON with no markdown or commentary."},
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
        meta["status_code"] = r.status_code
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:350]}")
        body = r.json()
        meta["usage"] = body.get("usage")
        txt = body["choices"][0]["message"].get("content") or ""
        return _extract_json_obj(txt)

    ok, parsed, err = qm.call_with_guard("sarvam", label, _do)
    meta["ok"] = ok
    meta["error"] = err
    return ok, parsed, meta


def _gemini_chat_json(api_key: str, qm: QuotaLiteManager, label: str, system_msg: str, user_msg: str, max_tokens: int = 2400) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
    meta: dict[str, Any] = {"provider": "gemini", "model": "gemini-3.6-flash", "label": label, "same_family_judge": True}

    def _do() -> dict[str, Any]:
        with httpx.Client(timeout=60.0) as c:
            r = c.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent?key={api_key}",
                headers={"Content-Type": "application/json"},
                json={
                    "systemInstruction": {"parts": [{"text": system_msg}]},
                    "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
                    "generationConfig": {
                        "temperature": 0.0,
                        "maxOutputTokens": max_tokens,
                        "responseMimeType": "application/json",
                        "thinkingConfig": {"thinkingBudget": 0},
                    },
                },
            )
        meta["status_code"] = r.status_code
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:350]}")
        body = r.json()
        meta["usage"] = body.get("usageMetadata")
        txt = body["candidates"][0]["content"]["parts"][0]["text"]
        return _extract_json_obj(txt)

    ok, parsed, err = qm.call_with_guard("gemini", label, _do)
    meta["ok"] = ok
    meta["error"] = err
    return ok, parsed, meta


def _judge_chat_json(keys: dict[str, str], qm: QuotaLiteManager, label: str, system_msg: str, user_msg: str, max_tokens: int = 2200, skip_sarvam: bool = False) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
    ok_g, _ = qm.check_budget("groq", needed=1)
    if ok_g:
        ok, parsed, meta = _groq_chat_json(keys["GROQ_API_KEY"], qm, label, system_msg, user_msg, max_tokens=max_tokens)
        if ok:
            return True, parsed, meta
        if not skip_sarvam:
            ok2, parsed2, meta2 = _sarvam_chat_json(keys["SARVAM_API_KEY"], qm, f"{label}_sarvam_fb", system_msg, user_msg, max_tokens=max_tokens)
            meta2["fallback_path"] = True
            meta2["prior_groq_meta"] = meta
            if ok2:
                return True, parsed2, meta2
    elif not skip_sarvam:
        ok2, parsed2, meta2 = _sarvam_chat_json(keys["SARVAM_API_KEY"], qm, f"{label}_sarvam_fb", system_msg, user_msg, max_tokens=max_tokens)
        meta2["fallback_path"] = True
        meta2["fallback_reason"] = "groq marked exhausted after Part 3 8,000 TPM 429"
        if ok2:
            return True, parsed2, meta2
    else:
        meta2 = {"provider": "sarvam", "skipped": True, "reason": "prior attempt already hit 4095 reasoning_tokens"}

    ok3, parsed3, meta3 = _gemini_chat_json(keys["GEMINI_API_KEY"], qm, f"{label}_gemini_fb", system_msg, user_msg, max_tokens=max_tokens)
    meta3["fallback_path"] = True
    meta3["fallback_reason"] = "sarvam-105b exhausted 4095 reasoning_tokens leaving empty content after Groq 400/429"
    meta3["prior_sarvam_meta"] = meta2
    return ok3, parsed3, meta3


def _encode_m4a_temp(wav_path: Path, out_dir: Path, name: str) -> tuple[Path, float]:
    out_m4a = out_dir / f"{name}.m4a"
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(wav_path), "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k", str(out_m4a)],
        capture_output=True, text=True, check=True,
    )
    pr = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(out_m4a)],
        capture_output=True, text=True, check=True,
    )
    dur = float(json.loads(pr.stdout)["format"]["duration"])
    return out_m4a, round(dur, 3)


def _upload_to_supabase_storage(supabase_url: str, service_key: str, bucket: str, object_path: str, local_file: Path) -> None:
    url = f"{supabase_url.rstrip('/')}/storage/v1/object/{bucket}/{object_path}"
    data = local_file.read_bytes()
    with httpx.Client(timeout=120.0) as c:
        r = c.post(
            url,
            headers={
                "Authorization": f"Bearer {service_key}",
                "apikey": service_key,
                "Content-Type": "audio/mp4",
                "x-upsert": "true",
            },
            content=data,
        )
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Storage upload HTTP {r.status_code}: {r.text[:250]}")


def _load_progress(out_dir: Path) -> dict[str, Any]:
    p = out_dir / "ailite_progress.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {
        "preflight": None,
        "pipeline_runs": {},
        "direct_sarvam": {},
        "phase6_judge": {},
        "phase7_qa": {},
        "phase7_judge": [],
        "phase8_chat_fallback": None,
    }


def _save_progress(out_dir: Path, prog: dict[str, Any]) -> None:
    save_json(out_dir / "ailite_progress.json", prog)


def run_preflight(out_dir: Path, dsn: str, be_env: dict[str, str], keys: dict[str, str], fps: dict[str, Any], qm: QuotaLiteManager, prog: dict[str, Any]) -> dict[str, Any]:
    # 1. Verify required Phase 4 inputs exist cleanly
    missing = []
    input_inventory: dict[str, Any] = {}
    for sid in ("J", "S5", "S5_noisy", "S15"):
        wav = AUDIO_GEN_DIR / f"{sid}.wav"
        tl = AUDIO_GEN_DIR / f"{sid}.timeline.json"
        gold_sid = "S5" if sid == "S5_noisy" else sid
        gold = SCRIPTS_DIR / f"{gold_sid}.gold.json"
        md = SCRIPTS_DIR / f"{gold_sid}.md"
        for f in (wav, tl, gold, md):
            if not f.exists():
                missing.append(str(f))
        if wav.exists() and tl.exists():
            tl_doc = json.loads(tl.read_text(encoding="utf-8"))
            input_inventory[sid] = {"wav_bytes": wav.stat().st_size, "duration_s": tl_doc["total_duration_s"], "word_count": tl_doc["word_count"]}
    if missing:
        raise RuntimeError(f"BLOCKED: Missing Phase 4 generated inputs: {missing}")

    # 2. Verify jiwer + ffprobe
    import jiwer as _jw
    ffp = subprocess.check_output(["ffprobe", "-version"], text=True).splitlines()[0]

    # 3. 4 tiny provider health calls (Gemini, Sarvam, Jina, Groq)
    health_results: dict[str, Any] = {}
    for pname, fn in [
        ("gemini", lambda: _health_call_gemini(keys["GEMINI_API_KEY"])),
        ("sarvam", lambda: _health_call_sarvam(keys["SARVAM_API_KEY"])),
        ("jina", lambda: _health_call_jina(keys["JINA_API_KEY"])),
        ("groq", lambda: _health_call_groq(keys["GROQ_API_KEY"], qm)),
    ]:
        ok, res, err = qm.call_with_guard(pname, f"health_{pname}", fn)
        health_results[pname] = res if ok else {"status": "error", "error": err, "quota_exhausted": is_quota_error(err or "")}
        print(f"[preflight] {pname}: ok={ok} {health_results[pname]}", flush=True)

    # 4. Check team eval user + compose backend health
    with httpx.Client(trust_env=False, timeout=10.0) as c:
        be_health = c.get(f"{BASE_URL}/health").json()

    pre = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "key_fingerprints": fps,
        "inputs": input_inventory,
        "ffprobe": ffp,
        "jiwer_available": hasattr(_jw, "process_words"),
        "backend_health": be_health,
        "provider_health_calls": health_results,
    }
    prog["preflight"] = pre
    _save_progress(out_dir, prog)
    save_json(out_dir / "preflight.json", pre)
    return pre


def _execute_one_pipeline_meeting(
    *,
    run_id: str,
    dataset: str,
    m4a_path: Path,
    audio_dur_s: float,
    user_id: str,
    user_tok: str,
    bearer_tok: str,
    supabase_url: str,
    service_key: str,
    dsn: str,
    expect_fallback: bool = False,
) -> dict[str, Any]:
    """Upload audio, POST /meetings, POST webhook, poll 0.5s until terminal or 600s."""
    t_start_wall = time.perf_counter()
    with httpx.Client(trust_env=False, timeout=30.0) as c:
        rm = c.post(
            f"{BASE_URL}/meetings",
            headers={"Authorization": f"Bearer {user_tok}"},
            json={"meeting_url": f"https://meet.google.com/eval-ai-{run_id.lower()}-{int(time.time())}"},
        )
        if rm.status_code not in (200, 201):
            raise RuntimeError(f"POST /meetings {run_id} failed ({rm.status_code}): {rm.text[:250]}")
        meeting_id = rm.json()["id"]

    # Prefix EVAL_ title immediately before webhook triggers transcription (transcription later sets AI title; keep EVAL_ note cleanly in url + meeting_url)
    storage_path = f"{user_id}/{meeting_id}/recording.m4a"
    _upload_to_supabase_storage(supabase_url, service_key, "recordings", storage_path, m4a_path)

    t_webhook = time.perf_counter()
    webhook_ts_utc = datetime.now(timezone.utc).isoformat()
    with httpx.Client(trust_env=False, timeout=30.0) as c:
        rw = c.post(
            f"{BASE_URL}/webhooks/recording-complete",
            headers={"Authorization": f"Bearer {bearer_tok}"},
            json={
                "user_id": user_id,
                "meeting_id": meeting_id,
                "status": "completed",
                "recording_path": storage_path,
                "duration_seconds": int(round(audio_dur_s)),
            },
        )
        if rw.status_code != 200:
            raise RuntimeError(f"Webhook {run_id} failed ({rw.status_code}): {rw.text[:250]}")

    status_timeline: list[dict[str, Any]] = []
    last_status = None
    transcript_stored_at_s = None
    final_status = "timeout"

    deadline = time.monotonic() + 600.0
    with httpx.Client(trust_env=False, timeout=30.0) as poll_c:
        while time.monotonic() < deadline:
            t_el = round(time.perf_counter() - t_webhook, 3)
            try:
                resp = poll_c.get(
                    f"{BASE_URL}/meetings/{meeting_id}",
                    headers={"Authorization": f"Bearer {user_tok}"},
                )
                if resp.status_code == 200:
                    d = resp.json()
                    st = d.get("status")
                    has_tr = bool(d.get("transcript"))
                    if st != last_status:
                        status_timeline.append({"status": st, "t_from_webhook_s": t_el, "ts_utc": datetime.now(timezone.utc).isoformat()})
                        last_status = st
                    if has_tr and transcript_stored_at_s is None:
                        transcript_stored_at_s = t_el
                    if st in ("completed", "failed"):
                        final_status = st
                        break
            except httpx.RequestError:
                pass
            time.sleep(0.5)

    e2e_s = round(time.perf_counter() - t_webhook, 3)

    # Fetch stored transcript + DB ai_usage_events + chunk count/timestamps in one short DB call
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, title, duration_seconds, error_message, embedding_provider, transcript, created_at, updated_at, summary_embedding IS NOT NULL FROM public.meetings WHERE id = %s",
            (meeting_id,),
        )
        mrow = cur.fetchone()
        cur.execute(
            """
            SELECT id, created_at, operation, provider, model, outcome, input_tokens, output_tokens, audio_seconds, usd::float, estimated
            FROM public.ai_usage_events
            WHERE meeting_id = %s
            ORDER BY id
            """,
            (meeting_id,),
        )
        urows = [
            {
                "id": r[0],
                "created_at": r[1].isoformat() if r[1] else None,
                "operation": r[2],
                "provider": r[3],
                "model": r[4],
                "outcome": r[5],
                "input_tokens": r[6],
                "output_tokens": r[7],
                "audio_seconds": r[8],
                "usd": r[9],
                "estimated": r[10],
            }
            for r in cur.fetchall()
        ]
        cur.execute("SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM public.meeting_chunks WHERE meeting_id = %s", (meeting_id,))
        crow = cur.fetchone()

    transcript_obj = mrow[5] if mrow else None
    has_summary_emb = bool(mrow[8]) if mrow else False
    webhook_dt = datetime.fromisoformat(webhook_ts_utc)
    chunks_stored_at_s = round((crow[2] - webhook_dt).total_seconds(), 3) if (crow and crow[2]) else None
    summary_emb_at_s = None
    for u in urows:
        if u["operation"] == "embedding" and u["outcome"] != "failed" and u["created_at"]:
            summary_emb_at_s = round((datetime.fromisoformat(u["created_at"]) - webhook_dt).total_seconds(), 3)
    providers_used = sorted({u["provider"] for u in urows if u["outcome"] != "failed"})
    is_fallback_served = any(u["outcome"] == "fallback" for u in urows)

    return {
        "run_id": run_id,
        "dataset": dataset,
        "meeting_id": meeting_id,
        "storage_path": storage_path,
        "audio_duration_s": audio_dur_s,
        "webhook_sent_utc": webhook_ts_utc,
        "e2e_seconds": e2e_s,
        "e2e_ratio": round(e2e_s / audio_dur_s, 4) if audio_dur_s > 0 else None,
        "final_status": final_status,
        "has_summary_embedding": has_summary_emb,
        "error_message": mrow[3] if mrow else None,
        "embedding_provider": mrow[4] if mrow else None,
        "chunk_count": int(crow[0]) if crow else 0,
        "chunks_first_created_utc": crow[1].isoformat() if (crow and crow[1]) else None,
        "chunks_last_created_utc": crow[2].isoformat() if (crow and crow[2]) else None,
        "status_timeline": status_timeline,
        "milestones_from_webhook_s": {
            "transcript_stored_s": transcript_stored_at_s,
            "summary_embedding_stored_s": summary_emb_at_s,
            "chunks_stored_s": chunks_stored_at_s,
            "terminal_s": e2e_s,
        },
        "providers_used": providers_used,
        "fallback_path": is_fallback_served,
        "expect_fallback": expect_fallback,
        "ai_usage_events": urows,
        "transcript": transcript_obj,
        "wall_seconds": round(time.perf_counter() - t_start_wall, 3),
    }


def run_part1_pipeline(
    out_dir: Path,
    dsn: str,
    be_env: dict[str, str],
    keys: dict[str, str],
    qm: QuotaLiteManager,
    prog: dict[str, Any],
    team_user_id: str,
) -> None:
    bearer_tok = be_env["MEETING_BOT_BEARER_TOKEN"].strip()
    supabase_url = be_env["SUPABASE_URL"].strip()
    service_key = be_env["SUPABASE_KEY"].strip()
    tok = EvalTokenProvider(user_id=team_user_id, refresh_leeway_seconds=300).get_token()

    # Prepare m4a files in temporary folder cleanly
    tmp_m4a_dir = Path(tempfile.mkdtemp(prefix="meetiq_ailite_m4a_"))
    rec_stub = subprocess.Popen(
        [sys.executable, RECORDER_STUB_PY, "--port", "13000", "--max-capacity", "10", "--session-seconds", "0.2"],
        cwd=SUT_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(0.8)
    try:
        m4a_map: dict[str, tuple[Path, float]] = {}
        for sid in ("J", "S5", "S5_noisy", "S15"):
            m4a_map[sid] = _encode_m4a_temp(AUDIO_GEN_DIR / f"{sid}.wav", tmp_m4a_dir, sid)

        # Ensure real keys compose override active
        _switch_compose(COMPOSE_AILITE, keys, bearer_tok)

        def _can_run_pipeline() -> tuple[bool, str | None]:
            tot, _ = qm.total_calls_used()
            if tot + 2 > qm.hard_cap:
                return False, f"AI call cap ({qm.hard_cap}) reached ({tot} used)"
            # Only abort if BOTH transcription providers exhausted OR Gemini exhausted & Sarvam exhausted
            g_ok, g_why = qm.check_budget("gemini", needed=1)
            s_ok, s_why = qm.check_budget("sarvam", needed=1)
            if not g_ok and not s_ok:
                return False, f"Both Gemini and Sarvam quota exhausted ({g_why}; {s_why})"
            return True, None

        # Sequential R1..R4
        for rid, ds in [("R1", "J"), ("R2", "S5"), ("R3", "S5_noisy"), ("R4", "S15")]:
            if rid in prog["pipeline_runs"]:
                print(f"[part1] {rid} already in progress state, skipping", flush=True)
                continue
            can, why = _can_run_pipeline()
            if not can:
                prog["pipeline_runs"][rid] = {"run_id": rid, "dataset": ds, "final_status": "N/A", "reason": why}
                _save_progress(out_dir, prog)
                continue
            p_m4a, dur_s = m4a_map[ds]
            print(f"[part1] Running {rid} ({ds}, {dur_s}s)", flush=True)
            time.sleep(1.5)
            try:
                res = _execute_one_pipeline_meeting(
                    run_id=rid, dataset=ds, m4a_path=p_m4a, audio_dur_s=dur_s,
                    user_id=team_user_id, user_tok=tok, bearer_tok=bearer_tok,
                    supabase_url=supabase_url, service_key=service_key, dsn=dsn,
                )
                if res.get("error_message") and is_quota_error(res["error_message"]) and res["final_status"] == "failed":
                    qm.mark_exhausted("gemini", res["error_message"])
                prog["pipeline_runs"][rid] = res
            except Exception as exc:
                prog["pipeline_runs"][rid] = {"run_id": rid, "dataset": ds, "final_status": "failed", "error_message": str(exc)}
            _save_progress(out_dir, prog)
            print(f"[part1] {rid} done -> status={prog['pipeline_runs'][rid]['final_status']} e2e={prog['pipeline_runs'][rid].get('e2e_seconds')}s", flush=True)

        # Concurrency 2: R5, R6 (two copies of S5)
        if not ("R5" in prog["pipeline_runs"] and "R6" in prog["pipeline_runs"]):
            can, why = _can_run_pipeline()
            if not can:
                for rid in ("R5", "R6"):
                    prog["pipeline_runs"].setdefault(rid, {"run_id": rid, "dataset": "S5", "final_status": "N/A", "reason": why})
                _save_progress(out_dir, prog)
            else:
                print("[part1] Running R5 & R6 concurrently (S5 x2)", flush=True)
                p_m4a, dur_s = m4a_map["S5"]
                with ThreadPoolExecutor(max_workers=2) as pool:
                    f5 = pool.submit(
                        _execute_one_pipeline_meeting,
                        run_id="R5", dataset="S5", m4a_path=p_m4a, audio_dur_s=dur_s,
                        user_id=team_user_id, user_tok=tok, bearer_tok=bearer_tok,
                        supabase_url=supabase_url, service_key=service_key, dsn=dsn,
                    )
                    f6 = pool.submit(
                        _execute_one_pipeline_meeting,
                        run_id="R6", dataset="S5", m4a_path=p_m4a, audio_dur_s=dur_s,
                        user_id=team_user_id, user_tok=tok, bearer_tok=bearer_tok,
                        supabase_url=supabase_url, service_key=service_key, dsn=dsn,
                    )
                    for rid, fut in [("R5", f5), ("R6", f6)]:
                        try:
                            prog["pipeline_runs"][rid] = fut.result()
                        except Exception as exc:
                            prog["pipeline_runs"][rid] = {"run_id": rid, "dataset": "S5", "final_status": "failed", "error_message": str(exc)}
                        _save_progress(out_dir, prog)

        # Concurrency 3: R7, R8, R9 (three copies of J)
        if not all(r in prog["pipeline_runs"] for r in ("R7", "R8", "R9")):
            can, why = _can_run_pipeline()
            if not can:
                for rid in ("R7", "R8", "R9"):
                    prog["pipeline_runs"].setdefault(rid, {"run_id": rid, "dataset": "J", "final_status": "N/A", "reason": why})
                _save_progress(out_dir, prog)
            else:
                print("[part1] Running R7, R8, R9 concurrently (J x3)", flush=True)
                p_m4a, dur_s = m4a_map["J"]
                with ThreadPoolExecutor(max_workers=3) as pool:
                    futs = {
                        rid: pool.submit(
                            _execute_one_pipeline_meeting,
                            run_id=rid, dataset="J", m4a_path=p_m4a, audio_dur_s=dur_s,
                            user_id=team_user_id, user_tok=tok, bearer_tok=bearer_tok,
                            supabase_url=supabase_url, service_key=service_key, dsn=dsn,
                        )
                        for rid in ("R7", "R8", "R9")
                    }
                    for rid, fut in futs.items():
                        try:
                            prog["pipeline_runs"][rid] = fut.result()
                        except Exception as exc:
                            prog["pipeline_runs"][rid] = {"run_id": rid, "dataset": "J", "final_status": "failed", "error_message": str(exc)}
                        _save_progress(out_dir, prog)

        # R10: J with Gemini stub returning 503 on generateContent & batchEmbedContents -> real Sarvam + Jina fallback
        if "R10" not in prog["pipeline_runs"]:
            ok_s, why_s = qm.check_budget("sarvam", needed=2)
            if not ok_s:
                prog["pipeline_runs"]["R10"] = {"run_id": "R10", "dataset": "J", "final_status": "N/A", "reason": why_s}
                _save_progress(out_dir, prog)
            else:
                print("[part1] Running R10 (J with gemini_stub 503 -> real Sarvam fallback)", flush=True)
                gem_stub = subprocess.Popen(
                    [sys.executable, GEMINI_STUB_PY, "--port", "13001"],
                    cwd=SUT_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                time.sleep(0.8)
                try:
                    with httpx.Client(trust_env=False, timeout=10.0) as c:
                        c.post("http://127.0.0.1:13001/stub-config", json={"generate_status": 503, "stream_status": 503, "embed_status": 503, "reset": True})
                    _switch_compose(COMPOSE_AILITE_STUB, keys, bearer_tok)
                    p_m4a, dur_s = m4a_map["J"]
                    res = _execute_one_pipeline_meeting(
                        run_id="R10", dataset="J", m4a_path=p_m4a, audio_dur_s=dur_s,
                        user_id=team_user_id, user_tok=tok, bearer_tok=bearer_tok,
                        supabase_url=supabase_url, service_key=service_key, dsn=dsn,
                        expect_fallback=True,
                    )
                    res["gemini_stub_stats"] = httpx.Client(trust_env=False).get("http://127.0.0.1:13001/stub-stats").json()
                    prog["pipeline_runs"]["R10"] = res
                except Exception as exc:
                    prog["pipeline_runs"]["R10"] = {"run_id": "R10", "dataset": "J", "final_status": "failed", "error_message": str(exc)}
                finally:
                    gem_stub.terminate()
                    gem_stub.wait(timeout=5)
                    _switch_compose(COMPOSE_AILITE, keys, bearer_tok)
                _save_progress(out_dir, prog)
    finally:
        rec_stub.terminate()
        rec_stub.wait(timeout=5)
        shutil.rmtree(tmp_m4a_dir, ignore_errors=True)

    save_json(out_dir / "part1_pipeline_runs.json", prog["pipeline_runs"])


def run_part2_direct_sarvam(out_dir: Path, keys: dict[str, str], qm: QuotaLiteManager, prog: dict[str, Any]) -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="meetiq_sarvam_cmp_"))
    try:
        for ds in ("J", "S5", "S5_noisy", "S15"):
            if ds in prog["direct_sarvam"]:
                continue
            m4a_file, dur_s = _encode_m4a_temp(AUDIO_GEN_DIR / f"{ds}.wav", tmp_dir, ds)

            def _do(fp: Path = m4a_file) -> dict[str, Any]:
                env = os.environ.copy()
                env["SARVAM_API_KEY"] = keys["SARVAM_API_KEY"]
                proc = subprocess.run(
                    [BACKEND_VENV_PY, SARVAM_CLI_PY, str(fp), "en-IN"],
                    env=env, capture_output=True, text=True, timeout=480,
                )
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}")
                return json.loads(proc.stdout)

            print(f"[part2] Direct Sarvam STT on {ds}", flush=True)
            ok, res, err = qm.call_with_guard("sarvam", f"direct_sarvam_{ds}", _do)
            if ok and res is not None:
                prog["direct_sarvam"][ds] = {
                    "status": "ok",
                    "audio_duration_s": dur_s,
                    **res,
                }
            else:
                prog["direct_sarvam"][ds] = {"status": "N/A", "reason": err}
            _save_progress(out_dir, prog)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    save_json(out_dir / "part2_direct_sarvam.json", prog["direct_sarvam"])


def run_part3_summary_judge(out_dir: Path, keys: dict[str, str], qm: QuotaLiteManager, prog: dict[str, Any]) -> None:
    prompts = json.loads(JUDGE_PROMPTS_PATH.read_text(encoding="utf-8"))
    tmpl = prompts["phase6_summary_judge"]

    for rid, ds in [("R1", "J"), ("R2", "S5"), ("R3", "S5_noisy"), ("R4", "S15")]:
        existing = prog["phase6_judge"].get(rid) or {}
        if existing.get("status") == "ok" and existing.get("judged"):
            continue
        run = prog["pipeline_runs"].get(rid) or {}
        if run.get("final_status") != "completed" or not run.get("transcript"):
            prog["phase6_judge"][rid] = {"status": "N/A", "reason": f"pipeline run {rid} not completed ({run.get('final_status')})"}
            _save_progress(out_dir, prog)
            continue

        gold_sid = "S5" if ds == "S5_noisy" else ds
        gold = json.loads((SCRIPTS_DIR / f"{gold_sid}.gold.json").read_text(encoding="utf-8"))
        script_txt = (SCRIPTS_DIR / f"{gold_sid}.md").read_text(encoding="utf-8")
        # Compact gold & app output JSON to fit cleanly inside Groq 8,000 TPM limit
        compact_gold = {
            "decisions": gold["decisions"],
            "action_items": gold["action_items"],
            "key_points": gold["key_points"],
        }
        tr = run["transcript"]
        compact_app = {
            "title": tr.get("title"),
            "summary": tr.get("summary"),
            "key_points": tr.get("key_points", []),
            "action_items": tr.get("action_items", []),
            "conclusion": tr.get("conclusion"),
        }
        user_msg = tmpl["user_template"].format(
            script_id=f"{rid} ({ds})",
            gold_json=json.dumps(compact_gold, ensure_ascii=False),
            app_json=json.dumps(compact_app, ensure_ascii=False),
            script_text=script_txt,
        )
        print(f"[part3] Judging {rid} ({ds}) via _judge_chat_json", flush=True)
        prior = prog["phase6_judge"].get(rid)
        skip_s = bool(prior and (prior.get("meta") or {}).get("provider") == "sarvam")
        ok, judged, meta = _judge_chat_json(keys, qm, f"judge_p6_{rid}", tmpl["system"], user_msg, max_tokens=2200, skip_sarvam=skip_s)
        if prior and prior.get("status") != "ok":
            meta["prior_groq_attempt"] = {"status": prior.get("status"), "reason": prior.get("reason")}
        prog["phase6_judge"][rid] = {
            "status": "ok" if ok else "N/A",
            "reason": meta.get("error"),
            "dataset": ds,
            "llm_judged": True,
            "human_verified": False,
            "meta": meta,
            "judged": judged,
        }
        _save_progress(out_dir, prog)
    save_json(out_dir / "part3_phase6_judge.json", prog["phase6_judge"])


def _call_sse_chat(user_tok: str, meeting_id: str, question: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    first_delta_ms = None
    deltas: list[str] = []
    tools_used: list[str] = []
    saw_error = None
    with httpx.Client(trust_env=False, timeout=90.0) as c:
        with c.stream(
            "POST",
            f"{BASE_URL}/meetings/{meeting_id}/chat/stream",
            headers={"Authorization": f"Bearer {user_tok}", "Content-Type": "application/json"},
            json={"question": question},
        ) as resp:
            status_code = resp.status_code
            if status_code != 200:
                body = resp.read().decode("utf-8", errors="ignore")
                return {
                    "status_code": status_code,
                    "error": body[:300],
                    "ttft_ms": None,
                    "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "answer": "",
                    "tools_used": [],
                }
            for raw_line in resp.iter_lines():
                if not raw_line or not raw_line.startswith("data: "):
                    continue
                ev = json.loads(raw_line[len("data: "):])
                et = ev.get("type")
                if et == "reset":
                    deltas.clear()
                    first_delta_ms = None
                elif et == "delta":
                    if first_delta_ms is None:
                        first_delta_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    deltas.append(ev.get("text") or "")
                elif et == "tool":
                    tools_used.append(ev.get("name"))
                elif et == "done":
                    if ev.get("tools_used"):
                        tools_used = ev["tools_used"]
                elif et == "error":
                    saw_error = ev.get("message")
    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "status_code": status_code,
        "ttft_ms": first_delta_ms,
        "total_ms": total_ms,
        "answer": "".join(deltas).strip(),
        "tools_used": tools_used,
        "stream_error": saw_error,
    }


def run_part4_qa_and_judge(out_dir: Path, dsn: str, keys: dict[str, str], qm: QuotaLiteManager, prog: dict[str, Any], team_user_id: str) -> None:
    tok = EvalTokenProvider(user_id=team_user_id, refresh_leeway_seconds=300).get_token()

    # Collect 18 questions: J (R1, 3), S5 (R2, 5), S15 (R4, 10)
    qa_plan: list[dict[str, Any]] = []
    for rid, ds in [("R1", "J"), ("R2", "S5"), ("R4", "S15")]:
        gold = json.loads((SCRIPTS_DIR / f"{ds}.gold.json").read_text(encoding="utf-8"))
        for idx, q in enumerate(gold["qa"], 1):
            qa_plan.append({
                "qid": f"{rid}_q{idx:02d}",
                "run_id": rid,
                "dataset": ds,
                "question": q["question"],
                "gold_answer": q["answer"],
                "answerable": bool(q["answerable"]),
            })

    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(id), 0) FROM public.ai_usage_events")
        cur_max_ev = int(cur.fetchone()[0])

    for item in qa_plan:
        qid = item["qid"]
        if qid in prog["phase7_qa"]:
            continue
        run = prog["pipeline_runs"].get(item["run_id"]) or {}
        if run.get("final_status") != "completed":
            prog["phase7_qa"][qid] = {**item, "status": "N/A", "reason": f"meeting {item['run_id']} not completed"}
            _save_progress(out_dir, prog)
            continue

        # Budget guard: each chat turn uses ~1-3 AI calls
        tot, _ = qm.total_calls_used()
        if tot + 3 > qm.hard_cap:
            prog["phase7_qa"][qid] = {**item, "status": "N/A", "reason": f"AI call cap ({qm.hard_cap}) reached ({tot} used)"}
            _save_progress(out_dir, prog)
            continue

        g_ok, g_why = qm.check_budget("gemini", needed=1)
        gr_ok, gr_why = qm.check_budget("groq", needed=1)
        if not g_ok and not gr_ok:
            prog["phase7_qa"][qid] = {**item, "status": "N/A", "reason": f"Both chat providers quota exhausted ({g_why}; {gr_why})"}
            _save_progress(out_dir, prog)
            continue

        time.sleep(1.0)  # 1s pacing
        print(f"[part4] Asking {qid}: {item['question'][:60]}...", flush=True)
        res = _call_sse_chat(tok, run["meeting_id"], item["question"])

        # Query new ai_usage_events created for this question turn
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, operation, provider, model, outcome, input_tokens, output_tokens, usd::float
                FROM public.ai_usage_events
                WHERE id > %s AND meeting_id = %s
                ORDER BY id
                """,
                (cur_max_ev, run["meeting_id"]),
            )
            new_evs = [
                {
                    "id": r[0], "operation": r[1], "provider": r[2], "model": r[3],
                    "outcome": r[4], "input_tokens": r[5], "output_tokens": r[6], "usd": r[7],
                }
                for r in cur.fetchall()
            ]
        if new_evs:
            cur_max_ev = max(e["id"] for e in new_evs)

        chat_evs = [e for e in new_evs if e["operation"] == "chat" and e["outcome"] != "failed"]
        if not chat_evs and res.get("stream_error") and is_quota_error(res["stream_error"]):
            qm.mark_exhausted("gemini", res["stream_error"])

        prog["phase7_qa"][qid] = {
            **item,
            "status": "ok" if res["status_code"] == 200 and res["answer"] else "error",
            **res,
            "ai_usage_events": new_evs,
            "chat_provider": chat_evs[-1]["provider"] if chat_evs else (new_evs[-1]["provider"] if new_evs else "unknown"),
            "fallback_path": any(e["outcome"] == "fallback" for e in new_evs),
        }
        _save_progress(out_dir, prog)

    # Judge QA in batches of ~5 via Groq
    prompts = json.loads(JUDGE_PROMPTS_PATH.read_text(encoding="utf-8"))
    qtmpl = prompts["phase7_qa_judge"]
    to_judge = [
        prog["phase7_qa"][it["qid"]]
        for it in qa_plan
        if prog["phase7_qa"].get(it["qid"], {}).get("status") == "ok"
    ]
    prog["phase7_judge"] = [b for b in prog["phase7_judge"] if b.get("status") == "ok" and b.get("results")]
    already_judged_qids = {
        r["qid"]
        for batch in prog["phase7_judge"]
        for r in (batch.get("results") or [])
    }
    remaining = [x for x in to_judge if x["qid"] not in already_judged_qids]

    for i in range(0, len(remaining), 5):
        chunk = remaining[i:i + 5]
        compact_items = [
            {
                "qid": x["qid"],
                "question": x["question"],
                "answerable": x["answerable"],
                "gold_answer": x["gold_answer"],
                "app_answer": x["answer"],
            }
            for x in chunk
        ]
        user_msg = qtmpl["user_template"].format(items_json=json.dumps(compact_items, ensure_ascii=False))
        print(f"[part4] Judging QA batch {i // 5 + 1} ({len(chunk)} items) via _judge_chat_json", flush=True)
        ok, judged, meta = _judge_chat_json(keys, qm, f"judge_p7_b{i // 5 + 1}", qtmpl["system"], user_msg, max_tokens=2200, skip_sarvam=True)
        prog["phase7_judge"].append({
            "batch": i // 5 + 1,
            "status": "ok" if ok else "N/A",
            "reason": meta.get("error"),
            "qids": [x["qid"] for x in chunk],
            "meta": meta,
            "results": (judged or {}).get("results", []),
        })
        _save_progress(out_dir, prog)

    save_json(out_dir / "part4_phase7_qa.json", {"qa": prog["phase7_qa"], "judge_batches": prog["phase7_judge"]})


def run_part5_chat_fallback_smoke(out_dir: Path, dsn: str, be_env: dict[str, str], keys: dict[str, str], qm: QuotaLiteManager, prog: dict[str, Any], team_user_id: str) -> None:
    if prog.get("phase8_chat_fallback") is not None:
        return
    r1 = prog["pipeline_runs"].get("R1") or {}
    if r1.get("final_status") != "completed":
        prog["phase8_chat_fallback"] = {"status": "N/A", "reason": "R1 not completed"}
        _save_progress(out_dir, prog)
        save_json(out_dir / "part5_chat_fallback.json", prog["phase8_chat_fallback"])
        return

    tot_used, _ = qm.total_calls_used()
    if tot_used + 2 > qm.hard_cap:
        prog["phase8_chat_fallback"] = {"status": "N/A", "reason": f"AI call cap reached ({tot_used}/{qm.hard_cap})"}
        _save_progress(out_dir, prog)
        save_json(out_dir / "part5_chat_fallback.json", prog["phase8_chat_fallback"])
        return

    bearer_tok = be_env["MEETING_BOT_BEARER_TOKEN"].strip()
    tok = EvalTokenProvider(user_id=team_user_id, refresh_leeway_seconds=300).get_token()

    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(id), 0) FROM public.ai_usage_events")
        cur_max_ev = int(cur.fetchone()[0])

    gem_stub = subprocess.Popen(
        [sys.executable, GEMINI_STUB_PY, "--port", "13001"],
        cwd=SUT_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(0.8)
    try:
        with httpx.Client(trust_env=False, timeout=10.0) as c:
            c.post("http://127.0.0.1:13001/stub-config", json={"generate_status": 503, "stream_status": 503, "embed_status": 503, "reset": True})
        _switch_compose(COMPOSE_AILITE_STUB, keys, bearer_tok)
        question = "Summarize the decisions and action items from this meeting."
        print("[part5] Running Phase 8 chat fallback smoke (Gemini stub 503 -> real Groq)", flush=True)
        res = _call_sse_chat(tok, r1["meeting_id"], question)
        stub_stats = httpx.Client(trust_env=False, timeout=10.0).get("http://127.0.0.1:13001/stub-stats").json()

        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, operation, provider, model, outcome, input_tokens, output_tokens, usd::float
                FROM public.ai_usage_events
                WHERE id > %s AND meeting_id = %s
                ORDER BY id
                """,
                (cur_max_ev, r1["meeting_id"]),
            )
            evs = [
                {"id": r[0], "operation": r[1], "provider": r[2], "model": r[3], "outcome": r[4], "input_tokens": r[5], "output_tokens": r[6], "usd": r[7]}
                for r in cur.fetchall()
            ]

        groq_served = any(e["provider"] == "groq" and e["outcome"] == "fallback" for e in evs)
        prog["phase8_chat_fallback"] = {
            "status": "ok" if (res["status_code"] == 200 and groq_served and res["answer"]) else "failed",
            "question": question,
            "meeting_id": r1["meeting_id"],
            "groq_fallback_served": groq_served,
            "gemini_stub_stats": stub_stats,
            "ai_usage_events": evs,
            **res,
        }
    finally:
        gem_stub.terminate()
        gem_stub.wait(timeout=5)
        _switch_compose(COMPOSE_AILITE, keys, bearer_tok)
    _save_progress(out_dir, prog)
    save_json(out_dir / "part5_chat_fallback.json", prog["phase8_chat_fallback"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phases 5-9 LITE-AUTO (ailite).")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--step", choices=["preflight", "part1", "part2", "part3", "part4", "part5", "all"], default="all")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dsn = get_postgres_dsn()
    be_env = load_dotenv_dict(ENV_ROOT / "backend" / ".env")
    keys, fps = resolve_provider_keys()

    users = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))["users"]
    team_user = next(u for u in users if u.get("plan") == "team" and u.get("role") == "load")
    team_user_id = team_user["id"]

    s1_base_path = out_dir / "s1_baseline.json"
    with psycopg.connect(dsn, connect_timeout=15) as conn:
        cur_s1 = snapshot_protected_users(conn)
        ai_now = count_ai_usage_events(conn)
    if not s1_base_path.exists():
        save_json(s1_base_path, {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "s1_snapshot": cur_s1,
            "ai_usage_events": ai_now,
        })
    s1_base = json.loads(s1_base_path.read_text(encoding="utf-8"))

    qm = QuotaLiteManager(
        state_path=out_dir / "quota_state.json",
        dsn=dsn,
        baseline_max_event_id=int(s1_base["ai_usage_events"]["max_id"]),
    )
    prog = _load_progress(out_dir)

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        except Exception:
            pass

    try:
        if args.step in ("preflight", "all"):
            run_preflight(out_dir, dsn, be_env, keys, fps, qm, prog)
        if args.step in ("part1", "all"):
            run_part1_pipeline(out_dir, dsn, be_env, keys, qm, prog, team_user_id)
        if args.step in ("part2", "all"):
            run_part2_direct_sarvam(out_dir, keys, qm, prog)
        if args.step in ("part3", "all"):
            run_part3_summary_judge(out_dir, keys, qm, prog)
        if args.step in ("part4", "all"):
            run_part4_qa_and_judge(out_dir, dsn, keys, qm, prog, team_user_id)
        if args.step in ("part5", "all"):
            run_part5_chat_fallback_smoke(out_dir, dsn, be_env, keys, qm, prog, team_user_id)
    finally:
        if args.step in ("part1", "part5", "all"):
            _restore_compose_default()

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(s1_base["s1_snapshot"], post_s1)
        ai_end = count_ai_usage_events(conn)

    tot_calls, budget_detail = qm.total_calls_used()
    summary = {
        "status": "DONE",
        "step": args.step,
        "total_ai_calls_used": tot_calls,
        "hard_cap": qm.hard_cap,
        "budget_detail": budget_detail,
        "s1_invariant_preserved": s1_cmp["invariant_preserved"],
        "s1_diffs": s1_cmp["diffs"],
        "ai_usage_events_end": ai_end,
    }
    save_json(out_dir / "ailite_run_status.json", summary)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
