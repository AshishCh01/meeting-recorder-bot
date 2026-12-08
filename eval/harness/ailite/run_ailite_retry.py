"""Finish incomplete items of MeetIQ LITE run (T1, T2, T3) with _retry outputs.

Rules enforced:
- Task AI call cap <= 30 (grand total <= 122 of 150).
- Short pacing waits <= 90s (75s between Groq calls; >= 35s between T3 chat re-asks).
- Zero retry loops: 1 attempt on Groq (openai/gpt-oss-120b, reasoning_effort=low, max_completion_tokens=4000),
  on 400/429/timeout try sarvam-105b ONCE (reasoning_effort=low, max_tokens=6000), else mark N/A.
- Keeps original raw files intact; writes *_retry.json outputs.
- Preserves S1 protected-user invariant and restores default docker compose.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg

EVAL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(EVAL_ROOT.parent))

from eval.harness.auth import EvalTokenProvider
from eval.harness.ailite.quota_lite import resolve_provider_keys
from eval.harness.safety import (
    EVAL_USERS_PATH,
    compare_protected_snapshots,
    count_ai_usage_events,
    get_postgres_dsn,
    load_dotenv_dict,
    save_json,
    snapshot_protected_users,
)

SUT_DIR = Path(r"E:\meeting-recorder-bot")
SCRIPTS_DIR = EVAL_ROOT / "data" / "scripts"
JUDGE_PROMPTS_V2_PATH = EVAL_ROOT / "harness" / "ailite" / "judge_prompts_v2.json"
COMPOSE_AILITE = str(EVAL_ROOT / "docker-compose.ailite.yml")
BASE_URL = "http://127.0.0.1:8000"

TASK_CALL_CAP = 30
GRAND_TOTAL_CAP = 122
GROQ_MIN_SPACING_S = 75.0
T3_QUESTION_SPACING_S = 35.0
RATE_LIMIT_TEXT = "experiencing high load or rate limits"


class RetryBudgetTracker:
    """Tracks direct retry calls + DB ai_usage_events deltas strictly <= TASK_CALL_CAP."""

    def __init__(self, *, dsn: str, prior_total_calls: int, baseline_max_id: int) -> None:
        self.dsn = dsn
        self.prior_total_calls = int(prior_total_calls)
        self.baseline_max_id = int(baseline_max_id)
        self.direct_calls: list[dict[str, Any]] = []
        self.direct_by_provider: dict[str, int] = {"groq": 0, "sarvam": 0, "gemini": 0}
        self._last_groq_mono: float | None = None

    def db_delta(self) -> tuple[int, dict[str, int]]:
        with psycopg.connect(self.dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT provider, COUNT(*) FROM public.ai_usage_events WHERE id > %s GROUP BY provider",
                (self.baseline_max_id,),
            )
            by_p = {str(r[0]): int(r[1]) for r in cur.fetchall()}
        return sum(by_p.values()), by_p

    def counts(self) -> dict[str, Any]:
        direct_n = len(self.direct_calls)
        db_n, db_by_p = self.db_delta()
        task_n = direct_n + db_n
        return {
            "task_calls_used": task_n,
            "task_cap": TASK_CALL_CAP,
            "prior_total_calls": self.prior_total_calls,
            "grand_total_calls": self.prior_total_calls + task_n,
            "grand_cap": GRAND_TOTAL_CAP,
            "direct_retry_calls": direct_n,
            "direct_by_provider": dict(self.direct_by_provider),
            "db_events_delta": db_n,
            "db_by_provider": db_by_p,
        }

    def can_spend(self, needed: int = 1) -> tuple[bool, str | None]:
        c = self.counts()
        if c["task_calls_used"] + needed > TASK_CALL_CAP:
            return False, f"task call cap reached ({c['task_calls_used']}/{TASK_CALL_CAP})"
        if c["grand_total_calls"] + needed > GRAND_TOTAL_CAP:
            return False, f"grand total cap reached ({c['grand_total_calls']}/{GRAND_TOTAL_CAP})"
        return True, None

    def wait_groq_spacing(self) -> float:
        if self._last_groq_mono is None:
            return 0.0
        elapsed = time.monotonic() - self._last_groq_mono
        rem = GROQ_MIN_SPACING_S - elapsed
        if rem > 0:
            wait_s = min(90.0, rem)
            print(f"[pacing] Sleeping {wait_s:.1f}s before next Groq call (TPM safety)...", flush=True)
            time.sleep(wait_s)
            return round(wait_s, 2)
        return 0.0

    def note_groq_call(self) -> None:
        self._last_groq_mono = time.monotonic()

    def record_direct(self, provider: str, label: str, ok: bool, latency_ms: float, status_code: int | None = None, error: str | None = None) -> None:
        self.direct_by_provider[provider] = self.direct_by_provider.get(provider, 0) + 1
        self.direct_calls.append({
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "provider": provider,
            "label": label,
            "ok": ok,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "error": (error or "")[:280] or None,
        })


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


def _call_groq_once(api_key: str, tracker: RetryBudgetTracker, label: str, system_msg: str, user_msg: str) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
    ok_b, why_b = tracker.can_spend(1)
    if not ok_b:
        return False, None, {"provider": "groq", "model": "openai/gpt-oss-120b", "ok": False, "error": why_b}

    waited = tracker.wait_groq_spacing()
    meta: dict[str, Any] = {
        "provider": "groq",
        "model": "openai/gpt-oss-120b",
        "label": label,
        "waited_before_s": waited,
        "max_completion_tokens": 4000,
        "reasoning_effort": "low",
    }
    t0 = time.perf_counter()
    tracker.note_groq_call()
    try:
        with httpx.Client(trust_env=False, timeout=60.0) as c:
            r = c.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": "openai/gpt-oss-120b",
                    "temperature": 0,
                    "max_completion_tokens": 4000,
                    "reasoning_effort": "low",
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_msg},
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
        dt = round((time.perf_counter() - t0) * 1000.0, 2)
        meta["status_code"] = r.status_code
        meta["latency_ms"] = dt
        meta["headers"] = {k: v for k, v in r.headers.items() if "ratelimit" in k.lower() or "retry" in k.lower()}
        if r.status_code >= 400:
            err = f"HTTP {r.status_code}: {r.text[:350]}"
            meta["ok"] = False
            meta["error"] = err
            tracker.record_direct("groq", label, False, dt, r.status_code, err)
            return False, None, meta
        body = r.json()
        meta["usage"] = body.get("usage")
        txt = body["choices"][0]["message"].get("content") or ""
        parsed = _extract_json_obj(txt)
        meta["ok"] = True
        tracker.record_direct("groq", label, True, dt, r.status_code)
        return True, parsed, meta
    except Exception as exc:
        dt = round((time.perf_counter() - t0) * 1000.0, 2)
        err = f"{type(exc).__name__}: {exc}"
        meta["ok"] = False
        meta["latency_ms"] = dt
        meta["error"] = err[:350]
        tracker.record_direct("groq", label, False, dt, meta.get("status_code"), err)
        return False, None, meta


def _call_sarvam_once(api_key: str, tracker: RetryBudgetTracker, label: str, system_msg: str, user_msg: str) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
    ok_b, why_b = tracker.can_spend(1)
    if not ok_b:
        return False, None, {"provider": "sarvam", "model": "sarvam-105b", "ok": False, "error": why_b}

    meta: dict[str, Any] = {
        "provider": "sarvam",
        "model": "sarvam-105b",
        "label": label,
        "max_tokens": 6000,
        "reasoning_effort": "low",
    }
    t0 = time.perf_counter()
    try:
        with httpx.Client(trust_env=False, timeout=90.0) as c:
            r = c.post(
                "https://api.sarvam.ai/v1/chat/completions",
                headers={"api-subscription-key": api_key, "Content-Type": "application/json"},
                json={
                    "model": "sarvam-105b",
                    "temperature": 0,
                    "reasoning_effort": "low",
                    "max_tokens": 6000,
                    "messages": [
                        {"role": "system", "content": system_msg + "\nReturn ONLY valid JSON with no markdown or commentary."},
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
        dt = round((time.perf_counter() - t0) * 1000.0, 2)
        meta["status_code"] = r.status_code
        meta["latency_ms"] = dt
        if r.status_code >= 400:
            err = f"HTTP {r.status_code}: {r.text[:350]}"
            meta["ok"] = False
            meta["error"] = err
            tracker.record_direct("sarvam", label, False, dt, r.status_code, err)
            return False, None, meta
        body = r.json()
        meta["usage"] = body.get("usage")
        txt = body["choices"][0]["message"].get("content") or ""
        parsed = _extract_json_obj(txt)
        meta["ok"] = True
        tracker.record_direct("sarvam", label, True, dt, r.status_code)
        return True, parsed, meta
    except Exception as exc:
        dt = round((time.perf_counter() - t0) * 1000.0, 2)
        err = f"{type(exc).__name__}: {exc}"
        meta["ok"] = False
        meta["latency_ms"] = dt
        meta["error"] = err[:350]
        tracker.record_direct("sarvam", label, False, dt, meta.get("status_code"), err)
        return False, None, meta


def _judge_once_with_fallback(keys: dict[str, str], tracker: RetryBudgetTracker, label: str, system_msg: str, user_msg: str) -> dict[str, Any]:
    """1 Groq attempt -> on failure 1 Sarvam attempt -> else N/A."""
    ok_g, parsed_g, meta_g = _call_groq_once(keys["GROQ_API_KEY"], tracker, label, system_msg, user_msg)
    if ok_g and parsed_g is not None:
        return {
            "status": "ok",
            "retry_attempt": True,
            "provider_used": "groq",
            "model_used": "openai/gpt-oss-120b",
            "fallback_path": False,
            "llm_judged": True,
            "human_verified": False,
            "groq_meta": meta_g,
            "sarvam_meta": None,
            "judged": parsed_g,
            "reason": None,
        }

    ok_s, parsed_s, meta_s = _call_sarvam_once(keys["SARVAM_API_KEY"], tracker, f"{label}_sarvam_fb", system_msg, user_msg)
    if ok_s and parsed_s is not None:
        return {
            "status": "ok",
            "retry_attempt": True,
            "provider_used": "sarvam",
            "model_used": "sarvam-105b",
            "fallback_path": True,
            "llm_judged": True,
            "human_verified": False,
            "groq_meta": meta_g,
            "sarvam_meta": meta_s,
            "judged": parsed_s,
            "reason": None,
        }

    return {
        "status": "N/A",
        "retry_attempt": True,
        "provider_used": None,
        "model_used": None,
        "fallback_path": True,
        "llm_judged": True,
        "human_verified": False,
        "groq_meta": meta_g,
        "sarvam_meta": meta_s,
        "judged": None,
        "reason": f"Groq failed ({meta_g.get('error')}); Sarvam fallback failed ({meta_s.get('error')})",
    }


def _switch_compose_eval(keys: dict[str, str]) -> None:
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["EVAL_GEMINI_API_KEY"] = keys["GEMINI_API_KEY"]
    env["EVAL_SARVAM_API_KEY"] = keys["SARVAM_API_KEY"]
    env["EVAL_JINA_API_KEY"] = keys["JINA_API_KEY"]
    env["EVAL_GROQ_API_KEY"] = keys["GROQ_API_KEY"]
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", COMPOSE_AILITE, "up", "-d", "--force-recreate", "backend", "worker"],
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
    raise RuntimeError("Backend did not become healthy after switching to eval compose")


def _restore_compose_default() -> None:
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "up", "-d", "--force-recreate", "backend", "worker"],
        cwd=SUT_DIR, env=env, capture_output=True, text=True, timeout=180,
    )


def _call_sse_chat(user_tok: str, meeting_id: str, question: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    first_delta_ms = None
    deltas: list[str] = []
    tools_used: list[str] = []
    saw_error = None
    try:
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
                        "saw_error": None,
                    }
                for raw_line in resp.iter_lines():
                    if not raw_line or not raw_line.startswith("data: "):
                        continue
                    ev = json.loads(raw_line[len("data: "):])
                    et = ev.get("type")
                    if et == "tool":
                        tools_used.append(str(ev.get("name")))
                    elif et == "delta":
                        if first_delta_ms is None:
                            first_delta_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        deltas.append(ev.get("text") or "")
                    elif et == "reset":
                        deltas.clear()
                    elif et == "error":
                        saw_error = ev.get("detail") or ev.get("message") or str(ev)
                    elif et == "done":
                        break
        return {
            "status_code": status_code,
            "error": saw_error,
            "saw_error": saw_error,
            "ttft_ms": first_delta_ms,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "answer": "".join(deltas).strip(),
            "tools_used": tools_used,
        }
    except Exception as exc:
        return {
            "status_code": None,
            "error": f"{type(exc).__name__}: {exc}"[:300],
            "saw_error": f"{type(exc).__name__}: {exc}"[:300],
            "ttft_ms": first_delta_ms,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "answer": "".join(deltas).strip(),
            "tools_used": tools_used,
        }


def run_t1(out_dir: Path, keys: dict[str, str], tracker: RetryBudgetTracker, part1: dict[str, Any], prompts: dict[str, Any]) -> dict[str, Any]:
    out_path = out_dir / "part3_phase6_judge_retry.json"
    res: dict[str, Any] = {}
    t_full = prompts["phase6_summary_judge_full"]
    t_match = prompts["phase6_summary_judge_match_only"]
    t_unsup = prompts["phase6_summary_judge_unsupported_only"]

    for rid, ds in [("R1", "J"), ("R2", "S5"), ("R3", "S5_noisy")]:
        gold_sid = "S5" if ds == "S5_noisy" else ds
        gold = json.loads((SCRIPTS_DIR / f"{gold_sid}.gold.json").read_text(encoding="utf-8"))
        script_txt = (SCRIPTS_DIR / f"{gold_sid}.md").read_text(encoding="utf-8")
        compact_gold = {"decisions": gold["decisions"], "action_items": gold["action_items"], "key_points": gold["key_points"]}
        tr = part1[rid]["transcript"]
        compact_app = {
            "title": tr.get("title"),
            "summary": tr.get("summary"),
            "key_points": tr.get("key_points", []),
            "action_items": tr.get("action_items", []),
            "conclusion": tr.get("conclusion"),
        }
        um = t_full["user_template"].format(
            script_id=f"{rid} ({ds})",
            gold_json=json.dumps(compact_gold, ensure_ascii=False),
            app_json=json.dumps(compact_app, ensure_ascii=False),
            script_text=script_txt,
        )
        print(f"[T1] Judging {rid} ({ds})", flush=True)
        entry = _judge_once_with_fallback(keys, tracker, f"t1_p6_{rid}", t_full["system"], um)
        entry["dataset"] = ds
        res[rid] = entry
        save_json(out_path, res)

    # R4 split into 2 calls
    gold_s15 = json.loads((SCRIPTS_DIR / "S15.gold.json").read_text(encoding="utf-8"))
    s15_script = (SCRIPTS_DIR / "S15.md").read_text(encoding="utf-8")
    tr_r4 = part1["R4"]["transcript"]
    compact_gold_r4 = {"decisions": gold_s15["decisions"], "action_items": gold_s15["action_items"], "key_points": gold_s15["key_points"]}
    compact_app_r4 = {
        "title": tr_r4.get("title"),
        "summary": tr_r4.get("summary"),
        "key_points": tr_r4.get("key_points", []),
        "action_items": tr_r4.get("action_items", []),
        "conclusion": tr_r4.get("conclusion"),
    }

    print("[T1] Judging R4 (S15) Part A: action items/decisions/key points", flush=True)
    um_match = t_match["user_template"].format(
        script_id="R4 (S15) match_only",
        gold_json=json.dumps(compact_gold_r4, ensure_ascii=False),
        app_json=json.dumps(compact_app_r4, ensure_ascii=False),
    )
    r4_match = _judge_once_with_fallback(keys, tracker, "t1_p6_R4_match", t_match["system"], um_match)
    res["R4_match"] = r4_match
    save_json(out_path, res)

    print("[T1] Judging R4 (S15) Part B: unsupported claims vs script only", flush=True)
    um_unsup = t_unsup["user_template"].format(
        script_id="R4 (S15) unsupported_only",
        app_json=json.dumps(compact_app_r4, ensure_ascii=False),
        script_text=s15_script,
    )
    r4_unsup = _judge_once_with_fallback(keys, tracker, "t1_p6_R4_unsup", t_unsup["system"], um_unsup)
    res["R4_unsupported"] = r4_unsup

    # Combined view for R4
    combined_j = None
    if r4_match["status"] == "ok" and r4_unsup["status"] == "ok":
        combined_j = {**(r4_match["judged"] or {}), **(r4_unsup["judged"] or {})}
        r4_status = "ok"
    elif r4_match["status"] == "ok":
        combined_j = {**(r4_match["judged"] or {}), "unsupported_summary_claims": None}
        r4_status = "partial"
    else:
        r4_status = "N/A"
    res["R4"] = {
        "status": r4_status,
        "retry_attempt": True,
        "dataset": "S15",
        "split_calls": ["R4_match", "R4_unsupported"],
        "match_provider": r4_match.get("provider_used"),
        "match_model": r4_match.get("model_used"),
        "unsupported_provider": r4_unsup.get("provider_used"),
        "unsupported_model": r4_unsup.get("model_used"),
        "llm_judged": True,
        "human_verified": False,
        "judged": combined_j,
        "reason": "; ".join(x for x in (r4_match.get("reason"), r4_unsup.get("reason")) if x) or None,
    }
    save_json(out_path, res)
    return res


def run_t2(out_dir: Path, keys: dict[str, str], tracker: RetryBudgetTracker, part4: dict[str, Any], prompts: dict[str, Any]) -> dict[str, Any]:
    out_path = out_dir / "part4_phase7_batch1_judge_retry.json"
    qids = ["R1_q01", "R1_q02", "R1_q03", "R2_q01", "R2_q02"]
    items = []
    for qid in qids:
        q = part4["qa"][qid]
        items.append({
            "qid": qid,
            "question": q["question"],
            "answerable": q["answerable"],
            "gold_answer": q["gold_answer"],
            "app_answer": q["answer"],
        })
    qtmpl = prompts["phase7_qa_judge"]
    um = qtmpl["user_template"].format(items_json=json.dumps(items, ensure_ascii=False))
    print(f"[T2] Judging Batch 1 ({len(qids)} items)", flush=True)
    entry = _judge_once_with_fallback(keys, tracker, "t2_p7_batch1", qtmpl["system"], um)
    entry["qids"] = qids
    save_json(out_path, entry)
    return entry


def run_t3(
    out_dir: Path,
    dsn: str,
    keys: dict[str, str],
    tracker: RetryBudgetTracker,
    part1: dict[str, Any],
    part4: dict[str, Any],
    prompts: dict[str, Any],
) -> dict[str, Any]:
    out_path = out_dir / "part4_phase7_t3_retry.json"
    eval_users = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))["users"]
    team_user = next(u for u in eval_users if u.get("plan") == "team" or u.get("tier") == "team")
    team_user_id = team_user["id"]
    tok = EvalTokenProvider(user_id=team_user_id, refresh_leeway_seconds=300).get_token()
    r4_meeting_id = part1["R4"]["meeting_id"]

    qids = ["R4_q05", "R4_q06", "R4_q07", "R4_q10"]
    reasked: dict[str, Any] = {}

    print("[T3] Switching backend/worker to eval/.env.eval keys for real chat endpoint check", flush=True)
    _switch_compose_eval(keys)
    try:
        for idx, qid in enumerate(qids):
            if idx > 0:
                print(f"[T3] Waiting {T3_QUESTION_SPACING_S:.0f}s before {qid}...", flush=True)
                time.sleep(T3_QUESTION_SPACING_S)
            ok_b, why_b = tracker.can_spend(2)
            if not ok_b:
                reasked[qid] = {
                    **part4["qa"][qid],
                    "retry_attempt": True,
                    "status": "N/A",
                    "failure_type": "budget_cap_reached",
                    "error": why_b,
                    "answer": "",
                }
                continue

            with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
                cur.execute("SELECT COALESCE(MAX(id), 0) FROM public.ai_usage_events")
                pre_max = int(cur.fetchone()[0])

            orig = part4["qa"][qid]
            print(f"[T3] Re-asking {qid}: {orig['question'][:60]}...", flush=True)
            res = _call_sse_chat(tok, r4_meeting_id, orig["question"])

            with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, operation, provider, model, outcome, input_tokens, output_tokens, usd::float
                    FROM public.ai_usage_events
                    WHERE id > %s AND meeting_id = %s
                    ORDER BY id
                    """,
                    (pre_max, r4_meeting_id),
                )
                evs = [
                    {"id": r[0], "operation": r[1], "provider": r[2], "model": r[3], "outcome": r[4], "input_tokens": r[5], "output_tokens": r[6], "usd": r[7]}
                    for r in cur.fetchall()
                ]

            ans = res.get("answer") or ""
            is_rate = RATE_LIMIT_TEXT in ans.lower()
            if res["status_code"] != 200:
                ftype = "http_error" if res["status_code"] else "request_timeout_or_conn_error"
                st = "failed"
            elif res.get("saw_error"):
                ftype = "sse_error_event"
                st = "failed"
            elif is_rate:
                ftype = "rate_limit_notice"
                st = "failed"
            elif not ans:
                ftype = "empty_stream"
                st = "failed"
            else:
                ftype = None
                st = "ok"

            chat_evs = [e for e in evs if e["operation"] == "chat"]
            served_ev = next((e for e in reversed(chat_evs) if e["outcome"] in ("ok", "fallback")), None) or (chat_evs[-1] if chat_evs else None)
            reasked[qid] = {
                "qid": qid,
                "run_id": orig["run_id"],
                "question": orig["question"],
                "answerable": orig["answerable"],
                "gold_answer": orig["gold_answer"],
                "retry_attempt": True,
                "status": st,
                "failure_type": ftype,
                "status_code": res["status_code"],
                "error": res.get("error"),
                "ttft_ms": res["ttft_ms"],
                "total_ms": res["total_ms"],
                "answer": ans,
                "tools_used": res["tools_used"],
                "chat_provider": served_ev["provider"] if served_ev else None,
                "chat_model": served_ev["model"] if served_ev else None,
                "fallback_path": any(e["outcome"] == "fallback" for e in evs),
                "ai_usage_events": evs,
            }
            save_json(out_path, {"reasked": reasked, "judge": None})
    finally:
        print("[T3] Restoring default docker compose configuration...", flush=True)
        _restore_compose_default()

    # Judge only genuine returned answers (never rate-limit notices or failures)
    valid_to_judge = [v for v in reasked.values() if v["status"] == "ok" and v["answer"]]
    judge_res: dict[str, Any]
    if valid_to_judge:
        qtmpl = prompts["phase7_qa_judge"]
        compact = [
            {
                "qid": x["qid"],
                "question": x["question"],
                "answerable": x["answerable"],
                "gold_answer": x["gold_answer"],
                "app_answer": x["answer"],
            }
            for x in valid_to_judge
        ]
        um = qtmpl["user_template"].format(items_json=json.dumps(compact, ensure_ascii=False))
        print(f"[T3] Judging {len(compact)} returned real answers in 1 call", flush=True)
        judge_res = _judge_once_with_fallback(keys, tracker, "t3_p7_judge", qtmpl["system"], um)
        judge_res["qids"] = [x["qid"] for x in valid_to_judge]
    else:
        judge_res = {
            "status": "N/A",
            "retry_attempt": True,
            "qids": [],
            "reason": "0 of 4 re-asked questions returned a valid non-failure answer",
            "judged": None,
        }

    final_t3 = {"reasked": reasked, "judge": judge_res}
    save_json(out_path, final_t3)
    return final_t3


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()
    out_dir = Path(args.out_dir)

    dsn = get_postgres_dsn()
    keys, fps = resolve_provider_keys()
    prompts = json.loads(JUDGE_PROMPTS_V2_PATH.read_text(encoding="utf-8"))
    prior_status = json.loads((out_dir / "ailite_run_status.json").read_text(encoding="utf-8"))
    part1 = json.loads((out_dir / "part1_pipeline_runs.json").read_text(encoding="utf-8"))
    part4 = json.loads((out_dir / "part4_phase7_qa.json").read_text(encoding="utf-8"))
    s1_base = json.loads((out_dir / "s1_baseline.json").read_text(encoding="utf-8"))

    # Verify S1 preserved at start
    with psycopg.connect(dsn, connect_timeout=15) as conn:
        cur_s1 = snapshot_protected_users(conn)
        pre_ev = count_ai_usage_events(conn)
    start_chk = compare_protected_snapshots(s1_base["s1_snapshot"], cur_s1)
    if not start_chk["invariant_preserved"]:
        raise RuntimeError(f"S1 invariant violation before retry: {start_chk}")

    tracker = RetryBudgetTracker(
        dsn=dsn,
        prior_total_calls=int(prior_status["total_ai_calls_used"]),
        baseline_max_id=int(pre_ev["max_id"]),
    )

    # Seed tracker with any already-completed T1/T2 direct calls if resuming
    t1_path = out_dir / "part3_phase6_judge_retry.json"
    t2_path = out_dir / "part4_phase7_batch1_judge_retry.json"
    t1_done = False
    t2_done = False
    seeded_calls: list[dict[str, Any]] = []
    if t1_path.exists():
        t1_existing = json.loads(t1_path.read_text(encoding="utf-8"))
        if all((t1_existing.get(k) or {}).get("status") == "ok" for k in ("R1", "R2", "R3", "R4_match", "R4_unsupported", "R4")):
            t1_done = True
            t1 = t1_existing
            for k in ("R1", "R2", "R3", "R4_match", "R4_unsupported"):
                ent = t1_existing[k]
                if ent.get("groq_meta"):
                    gm = ent["groq_meta"]
                    tracker.record_direct("groq", gm.get("label", f"t1_{k}"), bool(gm.get("ok")), gm.get("latency_ms") or 0.0, gm.get("status_code"), gm.get("error"))
                if ent.get("sarvam_meta"):
                    sm = ent["sarvam_meta"]
                    tracker.record_direct("sarvam", sm.get("label", f"t1_{k}_s"), bool(sm.get("ok")), sm.get("latency_ms") or 0.0, sm.get("status_code"), sm.get("error"))
    if t2_path.exists():
        t2_existing = json.loads(t2_path.read_text(encoding="utf-8"))
        if t2_existing.get("status") == "ok":
            t2_done = True
            t2 = t2_existing
            if t2_existing.get("groq_meta"):
                gm = t2_existing["groq_meta"]
                tracker.record_direct("groq", gm.get("label", "t2_p7_batch1"), bool(gm.get("ok")), gm.get("latency_ms") or 0.0, gm.get("status_code"), gm.get("error"))
            if t2_existing.get("sarvam_meta"):
                sm = t2_existing["sarvam_meta"]
                tracker.record_direct("sarvam", sm.get("label", "t2_p7_batch1_s"), bool(sm.get("ok")), sm.get("latency_ms") or 0.0, sm.get("status_code"), sm.get("error"))

    if not t1_done:
        t1 = run_t1(out_dir, keys, tracker, part1, prompts)
    if not t2_done:
        t2 = run_t2(out_dir, keys, tracker, part4, prompts)
    t3 = run_t3(out_dir, dsn, keys, tracker, part1, part4, prompts)

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        end_s1 = snapshot_protected_users(conn)
        end_ev = count_ai_usage_events(conn)
    end_chk = compare_protected_snapshots(s1_base["s1_snapshot"], end_s1)
    end_diffs = end_chk["diffs"]
    c = tracker.counts()

    status_out = {
        "status": "DONE",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "key_fingerprints": fps,
        "retry_baseline_max_event_id": int(pre_ev["max_id"]),
        "retry_end_max_event_id": int(end_ev["max_id"]),
        "budget": c,
        "direct_calls_log": tracker.direct_calls,
        "s1_invariant_preserved": bool(end_chk["invariant_preserved"]),
        "s1_diffs": end_diffs,
        "summary": {
            "t1_statuses": {k: t1[k]["status"] for k in ("R1", "R2", "R3", "R4_match", "R4_unsupported", "R4")},
            "t2_status": t2["status"],
            "t3_reask_statuses": {k: (v["status"], v.get("failure_type")) for k, v in t3["reasked"].items()},
            "t3_judge_status": t3["judge"]["status"],
        },
    }
    save_json(out_dir / "retry_run_status.json", status_out)
    print(json.dumps(status_out, indent=2))
    return 0 if len(end_diffs) == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
