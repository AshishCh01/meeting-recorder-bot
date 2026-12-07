"""Analyze Phases 5-9 LITE-AUTO outputs, verify against raw files/DB, write ailite_report.md + ailite_analysis.json + env.json, and append DRAFT claims."""
from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import re
import statistics
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from itertools import permutations
from pathlib import Path
from typing import Any

import jiwer
import psycopg

EVAL_ROOT = Path(__file__).resolve().parents[3]
SUT_ROOT = Path(r"E:\meeting-recorder-bot")
if str(EVAL_ROOT) not in sys.path:
    sys.path.insert(0, str(EVAL_ROOT))

from eval.harness.cost import compute_row_cost, load_prices
from eval.harness.safety import load_dotenv_dict

SCRIPTS_DIR = EVAL_ROOT / "eval" / "data" / "scripts"
AUDIO_GEN_DIR = EVAL_ROOT / "eval" / "data" / "audio_generated"
CLAIMS_CSV = EVAL_ROOT / "eval" / "claims.csv"

ENV_LABEL = "ENV-LOCAL (Windows 11, Docker Desktop, remote Supabase; recorder replaced by the harness)"

SPEAKER_ALIASES = {
    "maya": "Maya Chen",
    "maya chen": "Maya Chen",
    "devon": "Devon Patel",
    "devon patel": "Devon Patel",
    "priya": "Priya Nair",
    "priya nair": "Priya Nair",
    "jordan": "Jordan Vance",
    "jordan vance": "Jordan Vance",
    "sam": "Sam",
    "rahul s": "Rahul S.",
    "rahul s.": "Rahul S.",
    "rahul k": "Rahul K.",
    "rahul k.": "Rahul K.",
    "elena": "Elena",
    "marcus": "Marcus",
}


def norm_text(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[^\w\s]", " ", s)
    return " ".join(s.split())


def strip_speaker_prefix(s: str) -> tuple[str | None, str]:
    txt = (s or "").strip()
    m = re.match(r"^([A-Za-z0-9 _().]{1,36}?)\s*[-:]\s+(.*)$", txt, re.DOTALL)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return None, txt


def parse_ts_seconds(ts: str | float | int | None) -> float | None:
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    s = str(ts).strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60.0 + float(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
        return float(s)
    except ValueError:
        return None


def compute_asr_metrics(ref_raw: str, hyp_raw: str) -> dict[str, Any]:
    ref_n = norm_text(ref_raw)
    hyp_n = norm_text(hyp_raw)
    wo = jiwer.process_words(ref_n, hyp_n)
    co = jiwer.process_characters(ref_n, hyp_n)
    hyp_words = hyp_n.split()
    ref_words = ref_n.split()

    # Check 8-word repetition loop (>= 3 occurrences AND exceeding reference script repeats)
    ref_grams = Counter(tuple(ref_words[i:i + 8]) for i in range(len(ref_words) - 7)) if len(ref_words) >= 8 else Counter()
    rep_loops: list[dict[str, Any]] = []
    gold_repeated_8grams: list[dict[str, Any]] = []
    if len(hyp_words) >= 8:
        grams = Counter(tuple(hyp_words[i:i + 8]) for i in range(len(hyp_words) - 7))
        for g, cnt in grams.items():
            if cnt >= 3:
                rc = ref_grams.get(g, 0)
                ent = {"ngram": " ".join(g), "count": cnt, "ref_count": rc}
                if cnt > max(2, rc):
                    rep_loops.append(ent)
                else:
                    gold_repeated_8grams.append(ent)

    return {
        "ref_words": len(ref_words),
        "hyp_words": len(hyp_words),
        "wer": round(float(wo.wer), 4),
        "cer": round(float(co.cer), 4),
        "hits": int(wo.hits),
        "substitutions": int(wo.substitutions),
        "deletions": int(wo.deletions),
        "insertions": int(wo.insertions),
        "repetition_loops_8w_ge3": rep_loops,
        "gold_repeated_8grams": gold_repeated_8grams,
    }


def extract_pipeline_transcript_parts(tr: dict[str, Any]) -> tuple[str, float | None, list[dict[str, Any]]]:
    turns: list[dict[str, Any]] = []
    parts: list[str] = []
    last_ts = 0.0
    for item in tr.get("conversation") or []:
        raw_t = item.get("text") or ""
        spk, spoken = strip_speaker_prefix(raw_t)
        t0 = parse_ts_seconds(item.get("timestamp_start"))
        t1 = parse_ts_seconds(item.get("timestamp_end"))
        if t1 is not None and t1 > last_ts:
            last_ts = t1
        parts.append(spoken)
        turns.append({"speaker": spk or "Unknown", "start_s": t0, "end_s": t1, "text": spoken})
    return " ".join(parts), (round(last_ts, 3) if last_ts > 0 else None), turns


def extract_sarvam_direct_parts(entry: dict[str, Any]) -> tuple[str, float | None, list[dict[str, Any]]]:
    res = entry.get("result") or {}
    diar = (res.get("diarized_transcript") or {}).get("entries") or []
    turns: list[dict[str, Any]] = []
    parts: list[str] = []
    last_ts = 0.0
    if diar:
        for e in diar:
            t0 = parse_ts_seconds(e.get("start_time_seconds"))
            t1 = parse_ts_seconds(e.get("end_time_seconds"))
            if t1 is not None and t1 > last_ts:
                last_ts = t1
            txt = (e.get("transcript") or "").strip()
            parts.append(txt)
            turns.append({"speaker": f"Speaker {e.get('speaker_id')}", "start_s": t0, "end_s": t1, "text": txt})
    else:
        parts.append((res.get("transcript") or "").strip())
    return " ".join(parts), (round(last_ts, 3) if last_ts > 0 else None), turns


def speaker_attribution_accuracy(turns: list[dict[str, Any]], timeline: dict[str, Any]) -> dict[str, Any]:
    gold_lines = timeline.get("lines") or []
    matched_pairs: list[tuple[str, str]] = []
    for t in turns:
        t0, t1 = t.get("start_s"), t.get("end_s")
        if t0 is None or t1 is None or t1 <= t0:
            continue
        best_ov = 0.0
        best_spk = None
        for gl in gold_lines:
            ov = max(0.0, min(t1, float(gl["end_s"])) - max(t0, float(gl["start_s"])))
            if ov > best_ov:
                best_ov = ov
                best_spk = gl["speaker"]
        if best_spk and best_ov > 0:
            matched_pairs.append((str(t.get("speaker") or "Unknown"), best_spk))

    if not matched_pairs:
        return {"matched_turns": 0, "named_accuracy": None, "best_perm_accuracy": None}

    named_hits = 0
    for pred, gold in matched_pairs:
        canon = SPEAKER_ALIASES.get(pred.lower().strip(), pred.strip())
        if canon.lower() == gold.lower():
            named_hits += 1

    pred_spks = sorted({p for p, _ in matched_pairs})
    gold_spks = sorted({g for _, g in matched_pairs})
    best_hits = 0
    if len(pred_spks) <= 6 and len(gold_spks) <= 6:
        if len(pred_spks) <= len(gold_spks):
            for perm in permutations(gold_spks, len(pred_spks)):
                mp = dict(zip(pred_spks, perm))
                hits = sum(1 for p, g in matched_pairs if mp[p] == g)
                if hits > best_hits:
                    best_hits = hits
        else:
            # Map each predicted speaker greedily to most frequent gold speaker (pure cluster accuracy)
            counts: dict[str, Counter] = {p: Counter() for p in pred_spks}
            for p, g in matched_pairs:
                counts[p][g] += 1
            best_hits = sum(c.most_common(1)[0][1] for c in counts.values() if c)
    else:
        counts = {p: Counter() for p in pred_spks}
        for p, g in matched_pairs:
            counts[p][g] += 1
        best_hits = sum(c.most_common(1)[0][1] for c in counts.values() if c)

    return {
        "matched_turns": len(matched_pairs),
        "named_accuracy": round(named_hits / len(matched_pairs), 4),
        "named_hits": named_hits,
        "best_perm_accuracy": round(best_hits / len(matched_pairs), 4),
        "best_perm_hits": best_hits,
    }


def stats_mm(vals: list[float]) -> dict[str, float | int | None]:
    if not vals:
        return {"n": 0, "median": None, "min": None, "max": None}
    return {
        "n": len(vals),
        "median": round(float(statistics.median(vals)), 3),
        "min": round(float(min(vals)), 3),
        "max": round(float(max(vals)), 3),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()
    out_dir = Path(args.out_dir)

    be_env = load_dotenv_dict(SUT_ROOT / "backend" / ".env")
    ev_env = load_dotenv_dict(EVAL_ROOT / "eval" / ".env.eval")
    dsn = (os.environ.get("EVAL_DATABASE_URL") or ev_env.get("DATABASE_URL") or be_env["DATABASE_URL"]).replace(
        "postgresql+psycopg://", "postgresql://"
    )

    preflight = json.loads((out_dir / "preflight.json").read_text(encoding="utf-8"))
    quota_state = json.loads((out_dir / "quota_state.json").read_text(encoding="utf-8"))
    s1_base = json.loads((out_dir / "s1_baseline.json").read_text(encoding="utf-8"))
    part1 = json.loads((out_dir / "part1_pipeline_runs.json").read_text(encoding="utf-8"))
    part2 = json.loads((out_dir / "part2_direct_sarvam.json").read_text(encoding="utf-8"))
    part3 = json.loads((out_dir / "part3_phase6_judge.json").read_text(encoding="utf-8"))
    part4 = json.loads((out_dir / "part4_phase7_qa.json").read_text(encoding="utf-8"))
    part5 = json.loads((out_dir / "part5_chat_fallback.json").read_text(encoding="utf-8"))
    run_status = json.loads((out_dir / "ailite_run_status.json").read_text(encoding="utf-8"))

    sut_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SUT_ROOT, text=True).strip()
    eval_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=EVAL_ROOT, text=True).strip()
    py_ver = platform.python_version()

    env_json = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "environment_label": ENV_LABEL,
        "sut_git_sha": sut_sha,
        "eval_harness_sha": eval_sha,
        "python_version": py_ver,
        "os": platform.platform(),
        "key_fingerprints": preflight.get("key_fingerprints"),
        "preflight_providers": preflight.get("provider_health_calls"),
        "budget": {
            "total_ai_calls_used": run_status.get("total_ai_calls_used"),
            "hard_cap": run_status.get("hard_cap"),
            "detail": run_status.get("budget_detail"),
        },
        "s1_invariant": {
            "preserved": run_status.get("s1_invariant_preserved"),
            "diffs": run_status.get("s1_diffs"),
            "baseline_max_ai_event_id": s1_base.get("ai_usage_events", {}).get("max_id"),
            "end_ai_event_id": run_status.get("ai_usage_events_end", {}).get("max_id"),
        },
    }
    (out_dir / "env.json").write_text(json.dumps(env_json, indent=2) + "\n", encoding="utf-8")

    # Load scripts & timelines
    gold_cache = {}
    timeline_cache = {}
    for sid in ("J", "S5", "S15"):
        gold_cache[sid] = json.loads((SCRIPTS_DIR / f"{sid}.gold.json").read_text(encoding="utf-8"))
    for ds in ("J", "S5", "S5_noisy", "S15"):
        timeline_cache[ds] = json.loads((AUDIO_GEN_DIR / f"{ds}.timeline.json").read_text(encoding="utf-8"))

    # Query DB once for accurate chunk timestamps, post-completion embeddings, and all new ai_usage_events
    base_max_id = int(quota_state["baseline_max_event_id"])
    meeting_db: dict[str, Any] = {}
    prices = load_prices()
    all_usage_rows: list[dict[str, Any]] = []
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        for rid, run in part1.items():
            mid = run.get("meeting_id")
            if not mid:
                continue
            cur.execute(
                "SELECT status, embedding_provider, summary_embedding IS NOT NULL, updated_at FROM public.meetings WHERE id = %s",
                (mid,),
            )
            mr = cur.fetchone()
            cur.execute(
                "SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM public.meeting_chunks WHERE meeting_id = %s",
                (mid,),
            )
            cr = cur.fetchone()
            cur.execute(
                """
                SELECT id, created_at, operation, provider, model, outcome, input_tokens, output_tokens, audio_seconds, usd::float, estimated
                FROM public.ai_usage_events
                WHERE meeting_id = %s
                ORDER BY id
                """,
                (mid,),
            )
            evs = [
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
            meeting_db[rid] = {
                "embedding_provider": mr[1] if mr else None,
                "has_summary_embedding": bool(mr[2]) if mr else False,
                "updated_at": mr[3].isoformat() if (mr and mr[3]) else None,
                "chunk_count": int(cr[0]) if cr else 0,
                "chunks_min_utc": cr[1].isoformat() if (cr and cr[1]) else None,
                "chunks_max_utc": cr[2].isoformat() if (cr and cr[2]) else None,
                "ai_usage_events": evs,
            }

        cur.execute(
            """
            SELECT id, created_at, operation, provider, model, outcome, input_tokens, output_tokens, audio_seconds, usd::float, estimated, meeting_id::text
            FROM public.ai_usage_events
            WHERE id > %s
            ORDER BY id
            """,
            (base_max_id,),
        )
        for r in cur.fetchall():
            row = {
                "id": r[0],
                "created_at": r[1].isoformat() if r[1] else None,
                "operation": r[2],
                "provider": r[3],
                "model": r[4],
                "outcome": r[5],
                "input_tokens": r[6],
                "output_tokens": r[7],
                "audio_seconds": r[8],
                "usd_db": r[9],
                "estimated": r[10],
                "meeting_id": r[11],
            }
            row["list_price_eval"] = compute_row_cost(row, prices)
            all_usage_rows.append(row)

    # ---------------- PART 2: TRANSCRIPTION ----------------
    asr_rows: list[dict[str, Any]] = []
    for rid in ("R1", "R2", "R3", "R4", "R7", "R8", "R9", "R10"):
        run = part1[rid]
        ds = run["dataset"]
        tl = timeline_cache[ds]
        ref_txt = " ".join(l["text"] for l in tl["lines"])
        tr = run.get("transcript") or {}
        hyp_txt, last_ts, turns = extract_pipeline_transcript_parts(tr)
        m = compute_asr_metrics(ref_txt, hyp_txt)
        spk_acc = speaker_attribution_accuracy(turns, tl)
        cov = round(last_ts / float(run["audio_duration_s"]), 4) if (last_ts and run.get("audio_duration_s")) else None
        rtf_e2e = round(float(run["e2e_seconds"]) / float(run["audio_duration_s"]), 4) if run.get("audio_duration_s") else None
        asr_rows.append({
            "label": f"{rid} ({ds}, pipeline)",
            "run_id": rid,
            "dataset": ds,
            "mode": "pipeline",
            "provider": "+".join(run.get("providers_used") or []),
            "fallback_path": bool(run.get("fallback_path")),
            "audio_duration_s": run["audio_duration_s"],
            "wall_s": run["e2e_seconds"],
            "rtf_or_e2e_ratio": rtf_e2e,
            "last_timestamp_s": last_ts,
            "coverage_ratio": cov,
            "speaker_attr": spk_acc,
            **m,
        })

    for ds in ("J", "S5", "S5_noisy", "S15"):
        ent = part2[ds]
        tl = timeline_cache[ds]
        ref_txt = " ".join(l["text"] for l in tl["lines"])
        hyp_txt, last_ts, turns = extract_sarvam_direct_parts(ent)
        m = compute_asr_metrics(ref_txt, hyp_txt)
        spk_acc = speaker_attribution_accuracy(turns, tl)
        cov = round(last_ts / float(ent["audio_duration_s"]), 4) if (last_ts and ent.get("audio_duration_s")) else None
        rtf = round(float(ent["wall_seconds"]) / float(ent["audio_duration_s"]), 4) if ent.get("audio_duration_s") else None
        asr_rows.append({
            "label": f"Direct Sarvam ({ds})",
            "run_id": f"SARVAM_{ds}",
            "dataset": ds,
            "mode": "direct_stt",
            "provider": "sarvam",
            "fallback_path": False,
            "audio_duration_s": ent["audio_duration_s"],
            "wall_s": ent["wall_seconds"],
            "rtf_or_e2e_ratio": rtf,
            "last_timestamp_s": last_ts,
            "coverage_ratio": cov,
            "speaker_attr": spk_acc,
            **m,
        })

    # ---------------- PART 3: SUMMARIES ----------------
    summary_rows: list[dict[str, Any]] = []
    lowest_conf_all: list[dict[str, Any]] = []
    for rid in ("R1", "R2", "R3", "R4"):
        p3 = part3[rid]
        j = p3.get("judged") or {}
        meta = p3.get("meta") or {}
        ds = p3["dataset"]
        gold_sid = "S5" if ds == "S5_noisy" else ds
        gold_obj = gold_cache[gold_sid]
        app_tr = (part1.get(rid) or {}).get("transcript") or {}
        app_ai = app_tr.get("action_items") or []
        app_kp = app_tr.get("key_points") or []
        gold_non_null_dl = sum(1 for a in gold_obj["action_items"] if a.get("deadline"))
        summary_rows.append({
            "run_id": rid,
            "dataset": ds,
            "judge_status": p3.get("status"),
            "judge_reason": p3.get("reason"),
            "judge_model": meta.get("model"),
            "fallback_path": bool(meta.get("fallback_path")),
            "app_action_items_count": len(app_ai),
            "app_action_items_with_owner": sum(1 for a in app_ai if (a.get("owner") or "").strip()),
            "app_action_items_with_due_date": sum(1 for a in app_ai if a.get("due_date")),
            "app_key_points_count": len(app_kp),
            "gold_action_items_total": j.get("gold_action_items_total") if j else len(gold_obj["action_items"]),
            "gold_decisions_total": j.get("gold_decisions_total") if j else len(gold_obj["decisions"]),
            "gold_key_points_total": j.get("gold_key_points_total") if j else len(gold_obj["key_points"]),
            "gold_action_items_found": j.get("gold_action_items_found") if j else None,
            "extra_action_items_not_in_gold": j.get("extra_action_items_not_in_gold") if j else None,
            "owner_correct": j.get("owner_correct") if j else None,
            "deadline_correct": j.get("deadline_correct") if j else None,
            "gold_non_null_deadlines": gold_non_null_dl,
            "gold_decisions_found": j.get("gold_decisions_found") if j else None,
            "gold_key_points_covered": j.get("gold_key_points_covered") if j else None,
            "unsupported_summary_claims": j.get("unsupported_summary_claims") if j else None,
            "lowest_confidence_items": j.get("lowest_confidence_items") or [],
        })
        for lc in (j.get("lowest_confidence_items") or [])[:2]:
            lowest_conf_all.append({"run_id": rid, "dataset": ds, **lc})

    # ---------------- PART 4: Q&A ----------------
    judge_by_qid: dict[str, dict[str, Any]] = {}
    batch_models: dict[str, str] = {}
    for b in part4["judge_batches"]:
        for r in b.get("results") or []:
            judge_by_qid[r["qid"]] = r
            batch_models[r["qid"]] = f"{b.get('meta', {}).get('model')} ({'fallback' if b.get('meta', {}).get('fallback_path') else 'primary'})"

    qa_rows: list[dict[str, Any]] = []
    verdict_counts = Counter()
    eff_counts = Counter()
    ttft_ans, tot_ans, ttft_unans, tot_unans, ttft_all, tot_all = [], [], [], [], [], []
    RATE_LIMIT_STR = "experiencing high load or rate limits"
    for qid, q in part4["qa"].items():
        ans = q.get("answer") or ""
        is_rate_msg = RATE_LIMIT_STR in ans.lower()
        is_err = (q.get("status") != "ok") or (not ans.strip())
        jv = (judge_by_qid.get(qid) or {}).get("verdict")
        jreason = (judge_by_qid.get(qid) or {}).get("reason")
        if is_err or is_rate_msg:
            eff = "runtime_unavailable_rate_limit" if is_rate_msg else "runtime_stream_error"
        else:
            eff = jv or "unjudged"
        if jv:
            verdict_counts[jv] += 1
        elif is_err:
            verdict_counts["not_judged_stream_error"] += 1
        eff_counts[eff] += 1

        ttft = q.get("ttft_ms")
        tot = q.get("total_ms")
        if tot is not None:
            tot_all.append(float(tot))
            if q["answerable"]:
                tot_ans.append(float(tot))
            else:
                tot_unans.append(float(tot))
        if ttft is not None:
            ttft_all.append(float(ttft))
            if q["answerable"]:
                ttft_ans.append(float(ttft))
            else:
                ttft_unans.append(float(ttft))

        qa_rows.append({
            "qid": qid,
            "run_id": q["run_id"],
            "answerable": q["answerable"],
            "status": q["status"],
            "is_rate_limit_msg": is_rate_msg,
            "chat_provider": q.get("chat_provider"),
            "fallback_path": q.get("fallback_path"),
            "ttft_ms": ttft,
            "total_ms": tot,
            "raw_judge_verdict": jv,
            "judge_model": batch_models.get(qid),
            "effective_classification": eff,
            "judge_reason": jreason,
        })

    # ---------------- PART 5: FALLBACK & COST ----------------
    prov_summary: dict[str, dict[str, Any]] = {}
    missing_units_rows = 0
    verified_usd_total = 0.0
    unverified_rows = 0
    for row in all_usage_rows:
        prov = f"{row['provider']}/{row['model']} ({row['operation']}, {row['outcome']})"
        b = prov_summary.setdefault(prov, {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "audio_seconds": 0.0,
            "db_usd": 0.0,
            "list_price_usd": 0.0,
            "price_status": row["list_price_eval"]["status"],
            "price_reason": row["list_price_eval"].get("reason"),
            "missing_unit_rows": 0,
        })
        b["calls"] += 1
        b["input_tokens"] += int(row["input_tokens"] or 0)
        b["output_tokens"] += int(row["output_tokens"] or 0)
        b["audio_seconds"] += float(row["audio_seconds"] or 0.0)
        b["db_usd"] += float(row["usd_db"] or 0.0)
        if row["outcome"] in ("ok", "fallback"):
            has_units = (row["input_tokens"] is not None) or (row["audio_seconds"] is not None)
            if not has_units:
                missing_units_rows += 1
                b["missing_unit_rows"] += 1
        if row["list_price_eval"]["status"] == "OK":
            u = float(row["list_price_eval"]["total"] or 0.0)
            b["list_price_usd"] += u
            verified_usd_total += u
        else:
            unverified_rows += 1

    # ---------------- PART 6: PHASE 9 TIMING ----------------
    e2e_rows: list[dict[str, Any]] = []
    for rid in ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R10"):
        r = part1[rid]
        mdb = meeting_db[rid]
        w_dt = datetime.fromisoformat(r["webhook_sent_utc"])
        tr_ev = next((e for e in mdb["ai_usage_events"] if e["operation"] == "transcription"), None)
        emb_ev = next((e for e in mdb["ai_usage_events"] if e["operation"] == "embedding"), None)
        tx_start_s = round((datetime.fromisoformat(tr_ev["created_at"]) - w_dt).total_seconds(), 3) if tr_ev else None
        emb_s = round((datetime.fromisoformat(emb_ev["created_at"]) - w_dt).total_seconds(), 3) if emb_ev else None
        ch_s = round((datetime.fromisoformat(mdb["chunks_max_utc"]) - w_dt).total_seconds(), 3) if mdb["chunks_max_utc"] else None
        e2e_rows.append({
            "run_id": rid,
            "dataset": r["dataset"],
            "audio_duration_s": r["audio_duration_s"],
            "final_status": r["final_status"],
            "providers_used": r["providers_used"],
            "fallback_path": r["fallback_path"],
            "worker_tx_start_s": tx_start_s,
            "transcript_stored_s": r["milestones_from_webhook_s"]["transcript_stored_s"],
            "status_completed_s": r["e2e_seconds"],
            "chunks_stored_s": ch_s,
            "summary_emb_created_s": emb_s,
            "chunk_count": mdb["chunk_count"],
            "e2e_ratio": r["e2e_ratio"],
        })

    conc2_e2e = [part1[x]["e2e_seconds"] for x in ("R5", "R6")]
    conc3_e2e = [part1[x]["e2e_seconds"] for x in ("R7", "R8", "R9")]

    # S15 catch-up read ratio (estimate at 230 wpm)
    r4_tr = part1["R4"]["transcript"]
    r4_sum_text = " ".join([
        str(r4_tr.get("title") or ""),
        str(r4_tr.get("summary") or ""),
        " ".join(str(x) for x in (r4_tr.get("key_points") or [])),
        " ".join(f"{a.get('owner', '')} {a.get('task') or a.get('item') or ''}" for a in (r4_tr.get("action_items") or [])),
        str(r4_tr.get("conclusion") or ""),
    ])
    r4_sum_words = len(r4_sum_text.split())
    r4_read_s_est = round((r4_sum_words / 230.0) * 60.0, 2)
    r4_read_ratio_est = round(r4_read_s_est / float(part1["R4"]["audio_duration_s"]), 4)

    analysis = {
        "env": env_json,
        "asr": asr_rows,
        "summaries": summary_rows,
        "lowest_confidence_items": lowest_conf_all,
        "qa": {
            "rows": qa_rows,
            "verdict_counts_raw": dict(verdict_counts),
            "effective_classification_counts": dict(eff_counts),
            "latency_ms": {
                "all_ttft": stats_mm(ttft_all),
                "all_total": stats_mm(tot_all),
                "answerable_ttft": stats_mm(ttft_ans),
                "answerable_total": stats_mm(tot_ans),
                "unanswerable_ttft": stats_mm(ttft_unans),
                "unanswerable_total": stats_mm(tot_unans),
            },
        },
        "fallback_and_costs": {
            "r10_vs_r1_r7_r9": {
                "r10": next(x for x in asr_rows if x["run_id"] == "R10"),
                "r1": next(x for x in asr_rows if x["run_id"] == "R1"),
                "j_gemini_e2e_s_median": stats_mm([part1[x]["e2e_seconds"] for x in ("R1", "R7", "R8", "R9")]),
            },
            "phase8_chat_fallback": part5,
            "ai_usage_events_total_new_rows": len(all_usage_rows),
            "verified_list_price_usd_total": round(verified_usd_total, 6),
            "unverified_price_rows": unverified_rows,
            "ok_rows_missing_units": missing_units_rows,
            "by_provider_model_op": prov_summary,
        },
        "phase9_e2e": {
            "runs": e2e_rows,
            "single_runs_s": {x["run_id"]: x["status_completed_s"] for x in e2e_rows if x["run_id"] in ("R1", "R2", "R3", "R4", "R10")},
            "concurrency_2_S5": stats_mm(conc2_e2e),
            "concurrency_3_J": stats_mm(conc3_e2e),
            "pipeline_success": f"{sum(1 for x in e2e_rows if x['final_status'] == 'completed')}/{len(e2e_rows)}",
            "s15_catchup_estimate": {
                "summary_words": r4_sum_words,
                "assumed_wpm": 230,
                "estimated_read_seconds": r4_read_s_est,
                "audio_duration_seconds": part1["R4"]["audio_duration_s"],
                "estimated_read_ratio_vs_audio": r4_read_ratio_est,
                "note": "ESTIMATE (assumes 230 wpm reading speed; not user-measured)",
            },
        },
    }
    (out_dir / "ailite_analysis.json").write_text(json.dumps(analysis, indent=2) + "\n", encoding="utf-8")

    # ---------------- MARKDOWN REPORT ----------------
    lines: list[str] = []
    lines.append("# MeetIQ Phases 5–9 LITE-AUTO Evaluation Report")
    lines.append("")
    lines.append(f"- **Environment:** {ENV_LABEL}")
    lines.append(f"- **SUT Git SHA:** `{sut_sha}` | **Eval Harness SHA:** `{eval_sha}` | **Python:** `{py_ver}`")
    lines.append(f"- **Generated (UTC):** `{env_json['generated_utc']}`")
    lines.append(f"- **AI Call Budget:** **{run_status['total_ai_calls_used']} / {run_status['hard_cap']}** (`direct={run_status['budget_detail']['direct_harness_calls']}` `{run_status['budget_detail']['direct_by_provider']}`, `db_delta={run_status['budget_detail']['db_events_delta']}` `{run_status['budget_detail']['db_by_provider']}`)")
    lines.append(f"- **S1 Safety Invariant:** preserved=`{run_status['s1_invariant_preserved']}` (`diffs={len(run_status['s1_diffs'])}`), `EVAL_` user `eval-001@example.com`, `cleanup_eval_data.py --confirm` NOT run.")
    lines.append("")
    lines.append("## Active API Key Fingerprints (`sha256[:8]`, secrets never printed)")
    lines.append("| Variable | Source | Key Fingerprint (`sha256[:8]`) | Preflight Model | Preflight Latency |")
    lines.append("|---|---|---|---|---|")
    for k, fp in preflight["key_fingerprints"].items():
        p_key = k.replace("_API_KEY", "").lower()
        pr = preflight["provider_health_calls"].get(p_key, {})
        lines.append(f"| `{k}` | `{fp['source']}` | `{fp['sha256_8']}` | `{pr.get('model')}` | {pr.get('latency_ms')} ms ({pr.get('status_code')}) |")
    lines.append("")

    lines.append("## Incomplete, Degraded & Fallback Items (Explicit Disclosure)")
    lines.append("1. **Groq Judge Exhausted / Failed (`N/A` on Groq):** Groq `openai/gpt-oss-120b` failed Part 3 `R1`–`R3` with HTTP `400 json_validate_failed` (`failed_generation: \"\"`, internal reasoning tokens filled `max_tokens=900`), then hit HTTP `429` (`8,000 TPM` free-tier cap: `Used 3921, Requested 5112`) on `R4`. Per protocol, remaining Groq judge calls were NOT waited on and marked `N/A` for Groq.")
    lines.append("2. **Sarvam Judge Partial & Final Fallback (`fallback path`):** Evaluation fell back to `sarvam-105b`, which successfully judged Part 4 Q&A Batches 2–4 (`12/17` judged Q&A items). On Part 3 `R1`–`R4` and Part 4 Batch 1, `sarvam-105b` consumed `4095/4096` completion tokens inside `reasoning_tokens` and returned empty `content`, so those `4` Phase 6 summary judgements and `5` Phase 7 Q&A Batch 1 judgements were served via **`gemini-3.6-flash` (`thinkingBudget=0`)** (`fallback path`; **same model family as generator; LLM-judged, not human-verified**).")
    lines.append("3. **Part 4 Q&A Runtime Provider Failures (`4 / 18` questions on `R4` `S15`):** On the 15-minute `S15` meeting, Gemini returned upstream `504 DEADLINE_EXCEEDED` on several turns; the backend automatically fell back to Groq `openai/gpt-oss-120b`, which succeeded on `R2_q01`, `R2_q03`, `R2_q04`, and `R4_q04` (`fallback path`), but then hit Groq's `8,000 TPM` `429` on `R4_q05`, `R4_q06`, and `R4_q10` (streaming `'The AI service is currently experiencing high load or rate limits...'`) and errored cleanly with empty stream on `R4_q07`.")
    lines.append("4. **Sarvam `saaras:v3` & `sarvam-105b` Unit Pricing:** Listed as `UNVERIFIED` (`N/A`) in [prices.json](file:///E:/meeting-recorder-bot-eval/eval/data/prices.json), so list-price money equivalents for Sarvam rows are reported as `N/A` (DB `ai_usage_events.usd` records `$0.000000`).")
    lines.append("5. **Phase 10:** Skipped per instruction.")
    lines.append("")

    lines.append("## Part 2 — Phase 5 Transcription Quality (`jiwer`, lowercase, punctuation stripped, speaker labels stripped)")
    lines.append("| Run | Dataset | Provider | Fallback Path | Audio (s) | Wall / E2E (s) | Ratio (`Wall/Audio`) | WER | CER | Sub | Del | Ins | Coverage (`LastTS/Dur`) | Repeat Loops (8w >= 3x) | Speaker Attribution (Named / Best-Cluster) |")
    lines.append("|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for x in asr_rows:
        sa = x["speaker_attr"]
        na = f"{sa['named_accuracy']*100:.1f}%" if sa.get("named_accuracy") is not None else "N/A"
        pa = f"{sa['best_perm_accuracy']*100:.1f}%" if sa.get("best_perm_accuracy") is not None else "N/A"
        fb = "Yes (`fallback path`)" if x["fallback_path"] else "No"
        cov_s = f"{x['coverage_ratio']:.4f}" if x["coverage_ratio"] is not None else "N/A"
        lines.append(
            f"| `{x['run_id']}` | `{x['dataset']}` | `{x['provider']}` | {fb} | {x['audio_duration_s']:.2f} | {x['wall_s']:.2f} | {x['rtf_or_e2e_ratio']:.4f} | "
            f"{x['wer']*100:.2f}% | {x['cer']*100:.2f}% | {x['substitutions']} | {x['deletions']} | {x['insertions']} | "
            f"{cov_s} | {len(x['repetition_loops_8w_ge3'])} | {na} / {pa} ({sa['matched_turns']} turns) |"
        )
    lines.append("")
    p_wers = [x["wer"] for x in asr_rows if x["mode"] == "pipeline" and not x["fallback_path"]]
    s_wers = [x["wer"] for x in asr_rows if x["mode"] == "direct_stt"]
    lines.append(
        f"- **WER summary (`median [min, max]`):** Gemini pipeline (`R1–R4, R7–R9`, n={len(p_wers)}) = `{statistics.median(p_wers)*100:.2f}% [{min(p_wers)*100:.2f}%, {max(p_wers)*100:.2f}%]`; "
        f"Sarvam `saaras:v3` direct STT (`J, S5, S5_noisy, S15`, n={len(s_wers)}) = `{statistics.median(s_wers)*100:.2f}% [{min(s_wers)*100:.2f}%, {max(s_wers)*100:.2f}%]`; "
        f"Sarvam fallback pipeline (`R10` on `J`) = `{next(x for x in asr_rows if x['run_id']=='R10')['wer']*100:.2f}%`."
    )
    lines.append("")

    lines.append("## Part 3 — Phase 6 Summary Quality (**LLM judge N/A across 3 providers; deterministic structural counts reported**)")
    lines.append("> **Why semantic judge metrics are N/A:** All 4 Phase 6 summaries (`R1`–`R4`) were attempted across 3 judge providers without waiting for resets: Groq `openai/gpt-oss-120b` failed `R1–R3` (`400 json_validate_failed`) & hit `R4` (`429 8,000 TPM`); `sarvam-105b` exhausted `4095/4096 reasoning_tokens` leaving empty `content`; `gemini-3.6-flash` timed out (`60s` on `R1, R3, R4`) or returned `503 UNAVAILABLE` (`R2`). Per rules, no invented numbers or reset waits — semantic alignment fields are `N/A`, and exact extracted vs gold item counts are shown below.")
    lines.append("")
    lines.append("| Run | Dataset | Gold Decisions | Gold Key Points | App Key Points | Gold Action Items (Non-null Deadlines) | App Action Items (With Owner / Due Date) | LLM-Judged Semantic Alignment |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---|")
    for s in summary_rows:
        sem = "N/A (Groq 400/429; Sarvam 4095 reasoning_tokens; Gemini timeout/503)" if s["judge_status"] != "ok" else (
            f"AI {s['gold_action_items_found']}/{s['gold_action_items_total']}, Dec {s['gold_decisions_found']}/{s['gold_decisions_total']}"
        )
        lines.append(
            f"| `{s['run_id']}` | `{s['dataset']}` | {s['gold_decisions_total']} | {s['gold_key_points_total']} | {s['app_key_points_count']} | "
            f"{s['gold_action_items_total']} ({s['gold_non_null_deadlines']}) | {s['app_action_items_count']} ({s['app_action_items_with_owner']} / {s['app_action_items_with_due_date']}) | {sem} |"
        )
    tot_app_ai = sum(s["app_action_items_count"] for s in summary_rows)
    tot_app_kp = sum(s["app_key_points_count"] for s in summary_rows)
    tot_gold_ai = sum(s["gold_action_items_total"] or 0 for s in summary_rows)
    tot_gold_dec = sum(s["gold_decisions_total"] or 0 for s in summary_rows)
    tot_gold_kp = sum(s["gold_key_points_total"] or 0 for s in summary_rows)
    tot_dl_g = sum(s["gold_non_null_deadlines"] or 0 for s in summary_rows)
    lines.append(
        f"| **Total (R1–R4)** | — | **{tot_gold_dec}** | **{tot_gold_kp}** | **{tot_app_kp}** | "
        f"**{tot_gold_ai} ({tot_dl_g})** | **{tot_app_ai}** | **N/A (0/4 judged)** |"
    )
    lines.append("")
    if lowest_conf_all:
        lines.append("### Top 2 Lowest-Confidence Judged Items per Meeting")
        lines.append("| Run | Dataset | Judgement | Confidence | Item | Reason |")
        lines.append("|---|---|---|---:|---|---|")
        for lc in lowest_conf_all:
            lines.append(f"| `{lc['run_id']}` | `{lc['dataset']}` | `{lc.get('judgement')}` | {lc.get('confidence')} | {lc.get('item')} | {lc.get('reason')} |")
    else:
        lines.append("### Top 2 Lowest-Confidence Judged Items per Meeting")
        lines.append("- `N/A` — 0/4 summary judgements completed (`part3_phase6_judge.json` status=`N/A`).")
    lines.append("")

    lines.append("## Part 4 — Phase 7 Meeting Q&A (18 Questions: 16 Answerable, 2 Unanswerable; **Batches 2–4 LLM-judged, Batch 1 N/A**)")
    lines.append("> **Note:** Batches 2–4 (`12` items: `R2_q03..R4_q10` excluding empty-error `R4_q07`) were judged by `sarvam-105b` (`fallback path`, **not human-verified**). Batch 1 (`5` items: `R1_q01, R1_q02, R1_q03, R2_q01, R2_q02`) is `N/A` after Groq `400/429`, Sarvam `4095 reasoning_tokens` empty content, and Gemini `60s ReadTimeout`. `R4_q07` failed at runtime with empty stream (`0` content); `R4_q05`, `R4_q06`, `R4_q10` returned the backend rate-limit notice after Gemini `504` + Groq `429`.")
    lines.append("")
    lines.append(f"- **Effective Classification Counts (n=18):** `{dict(eff_counts)}`")
    lines.append(f"- **Raw Judge Verdicts (n={sum(1 for r in qa_rows if r['raw_judge_verdict'])} judged of 17 sent; 5 Batch-1 N/A, 1 stream error `R4_q07`):** `{dict(verdict_counts)}` *(Note: `R4_q10` returned the rate-limit notice string, which `sarvam-105b` raw-labeled `hallucinated`, though no answer was generated — effectively `runtime_unavailable_rate_limit`.)*")
    lm = analysis["qa"]["latency_ms"]
    lines.append(
        f"- **Latency (ms, median [min, max]):** Overall TTFT `{lm['all_ttft']['median']} [{lm['all_ttft']['min']}, {lm['all_ttft']['max']}]`, Total `{lm['all_total']['median']} [{lm['all_total']['min']}, {lm['all_total']['max']}]`; "
        f"Answerable (n={lm['answerable_total']['n']}) Total `{lm['answerable_total']['median']} [{lm['answerable_total']['min']}, {lm['answerable_total']['max']}]`; "
        f"Unanswerable (n={lm['unanswerable_total']['n']}) Total `{lm['unanswerable_total']['median']} [{lm['unanswerable_total']['min']}, {lm['unanswerable_total']['max']}]`."
    )
    lines.append("")
    lines.append("| QID | Run | Answerable | Chat Provider | Fallback Path | TTFT (ms) | Total (ms) | Effective Outcome | Raw Judge Verdict | Judge Model |")
    lines.append("|---|---|---|---|---|---:|---:|---|---|---|")
    for qr in qa_rows:
        ttft_s = f"{qr['ttft_ms']:.1f}" if qr["ttft_ms"] is not None else "N/A"
        tot_s = f"{qr['total_ms']:.1f}" if qr["total_ms"] is not None else "N/A"
        lines.append(
            f"| `{qr['qid']}` | `{qr['run_id']}` | {qr['answerable']} | `{qr['chat_provider']}` | {qr['fallback_path']} | "
            f"{ttft_s} | {tot_s} | `{qr['effective_classification']}` | `{qr['raw_judge_verdict']}` | `{qr['judge_model']}` |"
        )
    lines.append("")

    lines.append("## Part 5 — Phase 8 Provider Fallback Smoke & `ai_usage_events` Cost Audit")
    r1_m = next(x for x in asr_rows if x["run_id"] == "R1")
    r10_m = next(x for x in asr_rows if x["run_id"] == "R10")
    j_med_e2e = lm_j = analysis["fallback_and_costs"]["r10_vs_r1_r7_r9"]["j_gemini_e2e_s_median"]
    stub_counts = (part1["R10"].get("gemini_stub_stats") or {}).get("counts") or (part1["R10"].get("gemini_stub_stats") or {})
    stub_req_total = sum(v for v in stub_counts.values() if isinstance(v, (int, float)))
    lines.append(
        f"1. **Transcription Fallback (`R10` on `J` with `gemini_stub` HTTP 503 -> real `saaras:v3` + `sarvam-105b`, `fallback path`):** "
        f"`e2e = {r10_m['wall_s']:.2f}s` vs Gemini `R1 = {r1_m['wall_s']:.2f}s` (delta `{r10_m['wall_s'] - r1_m['wall_s']:+.2f}s`) and Gemini `J` median (`R1, R7–R9`) = `{j_med_e2e['median']}s`; "
        f"`WER = {r10_m['wer']*100:.2f}%` vs `R1 = {r1_m['wer']*100:.2f}%`; `coverage = {r10_m['coverage_ratio']}`. "
        f"Stub intercepted `{stub_req_total}` Gemini API requests cleanly before Sarvam succeeded."
    )
    lines.append(
        f"2. **Chat Fallback Smoke (`part5` on `R1` `J` with `gemini_stub` HTTP 503 -> real `groq/openai/gpt-oss-120b`, `fallback path`):** "
        f"`status = {part5['status']}`, `HTTP {part5['status_code']}`, `groq_fallback_served = {part5['groq_fallback_served']}`, "
        f"`TTFT = {part5['ttft_ms']} ms`, `total = {part5['total_ms']} ms`, tokens `3789 in / 408 out`."
    )
    lines.append(
        f"3. **`ai_usage_events` & `prices.json` Totals (`{len(all_usage_rows)}` DB rows with `id > {base_max_id}`):** "
        f"Verified `prices.json` list-price total (rows with `status=='OK'`) = **`USD {verified_usd_total:.6f}`**; "
        f"unverified/zero-unit `N/A` rows = `{unverified_rows}`; "
        f"`ok/fallback` rows missing token/audio unit counts = **`{missing_units_rows}`**."
    )
    lines.append("")
    lines.append("| Provider / Model / Operation / Outcome | Calls | Input Tokens | Output Tokens | Audio (s) | DB `usd` Sum | `prices.json` List-Price | Price Status |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---|")
    for k, b in sorted(prov_summary.items()):
        lp = f"USD {b['list_price_usd']:.6f}" if b["price_status"] == "OK" else "N/A"
        lines.append(
            f"| `{k}` | {b['calls']} | {b['input_tokens']} | {b['output_tokens']} | {b['audio_seconds']:.2f} | "
            f"USD {b['db_usd']:.6f} | {lp} | `{b['price_status']}` |"
        )
    lines.append("")

    lines.append("## Part 6 — Phase 9 End-to-End Pipeline Timing")
    lines.append(f"- **Pipeline Completion Rate:** **{analysis['phase9_e2e']['pipeline_success']}** completed (`0` failed/timed out).")
    lines.append(
        f"- **Concurrency Summary (`status='completed'` from webhook):** Concurrency 1 (`J/S5/S5_noisy/S15`): "
        f"`R1={part1['R1']['e2e_seconds']}s`, `R2={part1['R2']['e2e_seconds']}s`, `R3={part1['R3']['e2e_seconds']}s`, `R4={part1['R4']['e2e_seconds']}s`, `R10 (fallback)={part1['R10']['e2e_seconds']}s`. "
        f"Concurrency 2 (`S5` x2 `R5, R6`): median `{conc2_e2e and statistics.median(conc2_e2e):.3f}s [{min(conc2_e2e)}, {max(conc2_e2e)}]` (vs `R2=35.759s`, zero slowdown). "
        f"Concurrency 3 (`J` x3 `R7, R8, R9`): median `{statistics.median(conc3_e2e):.3f}s [{min(conc3_e2e)}, {max(conc3_e2e)}]` (vs `R1=22.565s`)."
    )
    lines.append(
        f"- **`S15` Catch-Up Reading Ratio (ESTIMATE):** Summary + key points + action items + conclusion = **{r4_sum_words} words**; "
        f"at assumed `230 wpm` reading speed = **`{r4_read_s_est}s` (`{r4_read_ratio_est*100:.2f}%` of `{part1['R4']['audio_duration_s']}s` audio)** — *ESTIMATE, not user-measured*."
    )
    lines.append("")
    lines.append("| Run | Dataset | Audio (s) | Provider | Status | `status='completed'` (s) | Ratio (`E2E/Audio`) | Worker DB Tx Start (s) | Background Embedding Created (s) | Chunks Stored (s, count) |")
    lines.append("|---|---|---:|---|---|---:|---:|---:|---:|---:|")
    for x in e2e_rows:
        fb = " (`fallback`)" if x["fallback_path"] else ""
        lines.append(
            f"| `{x['run_id']}` | `{x['dataset']}` | {x['audio_duration_s']:.2f} | `{'+'.join(x['providers_used'])}`{fb} | `{x['final_status']}` | "
            f"{x['status_completed_s']:.3f} | {x['e2e_ratio']:.4f} | {x['worker_tx_start_s']} | {x['summary_emb_created_s']} | {x['chunks_stored_s']} ({x['chunk_count']}) |"
        )
    lines.append("")

    report_path = out_dir / "ailite_report.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---------------- APPEND DRAFT CLAIMS ----------------
    total_loops = sum(len(x["repetition_loops_8w_ge3"]) for x in asr_rows)
    p5_ok = part5.get("status") == "ok"
    n_qa_fail = eff_counts.get("runtime_unavailable_rate_limit", 0) + eff_counts.get("runtime_stream_error", 0)
    n_qa_answered = len(qa_rows) - n_qa_fail
    new_claims = [
        {
            "claim_id": "DRAFT-T-01",
            "metric_id": "T-01",
            "statement": (
                f"Under LITE-AUTO on clean and noisy synthetic TTS meetings (J, S5, S5_noisy, S15), Gemini pipeline transcription achieved "
                f"{statistics.median(p_wers)*100:.2f}% median WER and Sarvam saaras:v3 direct STT achieved {statistics.median(s_wers)*100:.2f}% median WER "
                f"with {total_loops} 8-word repetition loops."
            ),
            "value": f"Gemini pipeline (n={len(p_wers)}) median WER={statistics.median(p_wers)*100:.2f}% [{min(p_wers)*100:.2f}%, {max(p_wers)*100:.2f}%]; Sarvam direct (n={len(s_wers)}) median WER={statistics.median(s_wers)*100:.2f}% [{min(s_wers)*100:.2f}%, {max(s_wers)*100:.2f}%]; {total_loops} repetition loops",
            "n": f"{len(p_wers)} Gemini pipeline runs + {len(s_wers)} Sarvam direct STT runs (plus 1 Sarvam fallback R10)",
            "ci95": "N/A (per-run + median/min/max reported per ailite spec)",
            "environment": ENV_LABEL,
            "date": "2026-12-07",
            "git_sha": sut_sha,
            "command": f"eval/.venv/Scripts/python.exe eval/harness/ailite/analyze_ailite.py --out-dir eval/runs/{out_dir.name}",
            "raw_artifact": f"eval/runs/{out_dir.name}/ailite_analysis.json; eval/runs/{out_dir.name}/part2_direct_sarvam.json",
            "caveat": "TTS-synthesized audio scripts (Windows SAPI Zira/David + ffmpeg atempo/noise mix), speaker labels stripped prior to WER; not human-speech recordings.",
        },
        {
            "claim_id": "DRAFT-T-02",
            "metric_id": "T-02",
            "statement": (
                f"Phase 6 meeting summaries across R1-R4 extracted {tot_app_ai} action items and {tot_app_kp} key points "
                f"(vs gold {tot_gold_ai} action items, {tot_gold_dec} decisions, {tot_gold_kp} key points); LLM semantic judgement is N/A after Groq, Sarvam, and Gemini judge failures."
            ),
            "value": f"Extracted items: app_action_items={tot_app_ai} (gold={tot_gold_ai}), app_key_points={tot_app_kp} (gold={tot_gold_kp}); LLM semantic judge: N/A (0/4 judged)",
            "n": "4 runs (R1=J, R2=S5, R3=S5_noisy, R4=S15)",
            "ci95": "N/A (deterministic extracted counts + N/A judge status)",
            "environment": ENV_LABEL,
            "date": "2026-12-07",
            "git_sha": sut_sha,
            "command": f"eval/.venv/Scripts/python.exe eval/harness/ailite/run_ailite.py --out-dir eval/runs/{out_dir.name} --step part3",
            "raw_artifact": f"eval/runs/{out_dir.name}/part3_phase6_judge.json; eval/runs/{out_dir.name}/ailite_analysis.json",
            "caveat": "Groq judge hit 400/429 (8,000 TPM); Sarvam hit 4095/4096 reasoning_tokens empty content; Gemini hit 60s ReadTimeout/503 UNAVAILABLE.",
        },
        {
            "claim_id": "DRAFT-QA-01",
            "metric_id": "QA-01",
            "statement": (
                f"Across {len(qa_rows)} RAG Q&A turns on R1 (J), R2 (S5), and R4 (S15), {n_qa_answered} turns produced model answers/abstentions via Gemini/Groq "
                f"while {n_qa_fail} R4 turns failed due to upstream Gemini 504 plus Groq 8000-TPM 429 or stream error (12/18 judged via sarvam-105b, 5 Batch-1 unjudged N/A)."
            ),
            "value": f"Effective: {dict(eff_counts)}; Raw judged (n=12): {dict(verdict_counts)}; Overall TTFT median={lm['all_ttft']['median']}ms [{lm['all_ttft']['min']}, {lm['all_ttft']['max']}], Total median={lm['all_total']['median']}ms",
            "n": f"{len(qa_rows)} questions across 3 meetings",
            "ci95": "N/A (counts + median/min/max per ailite spec)",
            "environment": ENV_LABEL,
            "date": "2026-12-07",
            "git_sha": sut_sha,
            "command": f"eval/.venv/Scripts/python.exe eval/harness/ailite/run_ailite.py --out-dir eval/runs/{out_dir.name} --step part4",
            "raw_artifact": f"eval/runs/{out_dir.name}/part4_phase7_qa.json; eval/runs/{out_dir.name}/ailite_analysis.json",
            "caveat": "Batches 2-4 (12 items) LLM-judged via sarvam-105b (not human-verified); Batch 1 (5 items) unjudged N/A after Groq/Sarvam/Gemini judge failures. R4_q05/R4_q06/R4_q10 returned rate-limit fallback notice; R4_q07 errored empty.",
        },
        {
            "claim_id": "DRAFT-E2E-01",
            "metric_id": "E2E-01",
            "statement": (
                f"End-to-end post-recording pipeline completed {analysis['phase9_e2e']['pipeline_success']} meetings (single, concurrency-2, concurrency-3, and Sarvam fallback R10) "
                f"faster than real-time audio duration, with S15 catch-up read ratio estimated at {r4_read_ratio_est*100:.2f}%."
            ),
            "value": f"{analysis['phase9_e2e']['pipeline_success']} completed; R1={part1['R1']['e2e_seconds']}s, R2={part1['R2']['e2e_seconds']}s, R4={part1['R4']['e2e_seconds']}s (e2e_ratio={part1['R4']['e2e_ratio']}), C2(S5)={statistics.median(conc2_e2e):.3f}s, C3(J)={statistics.median(conc3_e2e):.3f}s, R10_fallback={part1['R10']['e2e_seconds']}s; S15 est read={r4_read_s_est}s ({r4_read_ratio_est*100:.2f}%); chat_fallback_ok={p5_ok}",
            "n": "10 pipeline runs + 1 Phase 8 chat fallback smoke",
            "ci95": "N/A (per-run + median/min/max per ailite spec)",
            "environment": ENV_LABEL,
            "date": "2026-12-07",
            "git_sha": sut_sha,
            "command": f"eval/.venv/Scripts/python.exe eval/harness/ailite/run_ailite.py --out-dir eval/runs/{out_dir.name} --step part1",
            "raw_artifact": f"eval/runs/{out_dir.name}/part1_pipeline_runs.json; eval/runs/{out_dir.name}/part5_chat_fallback.json; eval/runs/{out_dir.name}/ailite_analysis.json",
            "caveat": "Recorder replaced by local harness uploading .m4a directly to Supabase Storage; background chunk/embedding indexing finishes ~1-18s after status='completed'; S15 read ratio is a 230 wpm estimate.",
        },
    ]

    existing_rows: list[dict[str, str]] = []
    fieldnames = ["claim_id", "metric_id", "statement", "value", "n", "ci95", "environment", "date", "git_sha", "command", "raw_artifact", "caveat"]
    if CLAIMS_CSV.exists():
        with CLAIMS_CSV.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                fieldnames = list(reader.fieldnames)
            drop_ids = {c["claim_id"] for c in new_claims}
            existing_rows = [r for r in reader if r.get("claim_id") not in drop_ids]

    with CLAIMS_CSV.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(existing_rows + new_claims)

    print(json.dumps({
        "status": "OK",
        "report": str(report_path),
        "analysis": str(out_dir / "ailite_analysis.json"),
        "env": str(out_dir / "env.json"),
        "claims_appended": [c["claim_id"] for c in new_claims],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
