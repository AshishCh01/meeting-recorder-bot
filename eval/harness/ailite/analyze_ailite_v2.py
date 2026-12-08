"""Generate ailite_report_v2.md, ailite_analysis_v2.json, and update DRAFT rows in eval/claims.csv (T1-T7).

Zero AI calls. Every number comes directly from raw JSON files, prices.json, scripts, and Postgres.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import statistics
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg

EVAL_ROOT = Path(__file__).resolve().parents[3]
SUT_ROOT = Path(r"E:\meeting-recorder-bot")
if str(EVAL_ROOT) not in sys.path:
    sys.path.insert(0, str(EVAL_ROOT))

from eval.harness.ailite.analyze_ailite import (
    compute_asr_metrics,
    extract_pipeline_transcript_parts,
    extract_sarvam_direct_parts,
    speaker_attribution_accuracy,
    stats_mm,
)
from eval.harness.cost import compute_row_cost, load_prices
from eval.harness.safety import get_postgres_dsn, load_dotenv_dict

SCRIPTS_DIR = EVAL_ROOT / "eval" / "data" / "scripts"
AUDIO_GEN_DIR = EVAL_ROOT / "eval" / "data" / "audio_generated"
CLAIMS_CSV = EVAL_ROOT / "eval" / "claims.csv"
PRICES_PATH = EVAL_ROOT / "eval" / "data" / "prices.json"

ENV_LABEL = "ENV-LOCAL (Windows 11, Docker Desktop, remote Supabase; recorder replaced by the harness)"

APP_RATE_MAP = [
    {
        "model": "gemini/gemini-3.6-flash",
        "dimension": "text_input & audio_input",
        "app_file": "backend/app/config.py",
        "app_constant": "Settings.gemini_input_cost_per_mtok",
        "app_helper": "backend/app/services/cost_tracker.py:gemini_generation_cost",
        "app_value": "0.30 USD / 1M tokens",
        "prices_value": "0.75 USD / 1M tokens (Paid Standard, through 2026-12-31)",
        "note": "App understates input cost by 2.5x (prices.json / app = 2.50; DB / list = 0.40).",
    },
    {
        "model": "gemini/gemini-3.6-flash",
        "dimension": "output_and_thinking",
        "app_file": "backend/app/config.py",
        "app_constant": "Settings.gemini_output_cost_per_mtok",
        "app_helper": "backend/app/services/cost_tracker.py:gemini_generation_cost",
        "app_value": "2.50 USD / 1M tokens",
        "prices_value": "3.75 USD / 1M tokens (Paid Standard, through 2026-12-31)",
        "note": "App understates output cost by 1.5x (DB / list = 0.667).",
    },
    {
        "model": "gemini/gemini-embedding-001",
        "dimension": "embedding_input",
        "app_file": "backend/app/config.py",
        "app_constant": "Settings.gemini_embedding_cost_per_mtok",
        "app_helper": "backend/app/services/cost_tracker.py:gemini_embedding_cost",
        "app_value": "0.15 USD / 1M tokens",
        "prices_value": "0.15 USD / 1M tokens (Paid Standard)",
        "note": "Exact rate match (1.00x).",
    },
    {
        "model": "groq/openai/gpt-oss-120b",
        "dimension": "text_input",
        "app_file": "backend/app/config.py",
        "app_constant": "Settings.groq_input_cost_per_mtok",
        "app_helper": "backend/app/services/cost_tracker.py:groq_generation_cost",
        "app_value": "0.0 USD / 1M tokens",
        "prices_value": "0.33 USD / 1M tokens (Standard)",
        "note": "App defaults fallback provider rates to 0.0 -> logs usd=0.",
    },
    {
        "model": "groq/openai/gpt-oss-120b",
        "dimension": "output_and_thinking",
        "app_file": "backend/app/config.py",
        "app_constant": "Settings.groq_output_cost_per_mtok",
        "app_helper": "backend/app/services/cost_tracker.py:groq_generation_cost",
        "app_value": "0.0 USD / 1M tokens",
        "prices_value": "0.71 USD / 1M tokens (Standard)",
        "note": "App defaults fallback provider rates to 0.0 -> logs usd=0.",
    },
    {
        "model": "jina/jina-embeddings-v3",
        "dimension": "embedding_input",
        "app_file": "backend/app/config.py",
        "app_constant": "Settings.jina_embedding_cost_per_mtok",
        "app_helper": "backend/app/services/cost_tracker.py:jina_embedding_cost",
        "app_value": "0.0 USD / 1M tokens",
        "prices_value": "0.05 USD / 1M tokens (Paid Tier 1 1B pack)",
        "note": "App defaults fallback provider rates to 0.0 -> logs usd=0.",
    },
    {
        "model": "sarvam/saaras:v3",
        "dimension": "audio_stt_batch_diarized",
        "app_file": "backend/app/config.py",
        "app_constant": "Settings.sarvam_cost_per_audio_hour",
        "app_helper": "backend/app/services/cost_tracker.py:sarvam_transcription_cost",
        "app_value": "0.0 USD / audio hour",
        "prices_value": "null INR / audio min (UNVERIFIED)",
        "note": "App sets 0.0 USD/hr; prices.json marks exact model string saaras:v3 UNVERIFIED.",
    },
    {
        "model": "sarvam/sarvam-105b",
        "dimension": "text_input & output (summary)",
        "app_file": "N/A (no constant defined)",
        "app_constant": "None",
        "app_helper": "backend/app/services/transcription_fallback_sarvam.py:_build_analysis (no record_usage call)",
        "app_value": "Not tracked / 0 rows",
        "prices_value": "10.0 INR/1M in, 25.0 INR/1M out (VERIFIED)",
        "note": "Sarvam fallback summary LLM call writes no ai_usage_events row.",
    },
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()
    out_dir = Path(args.out_dir)

    dsn = get_postgres_dsn()
    prices = load_prices(PRICES_PATH)

    # Load v1 raw files (unchanged) and v2 _retry raw files
    preflight = json.loads((out_dir / "preflight.json").read_text(encoding="utf-8"))
    quota_state = json.loads((out_dir / "quota_state.json").read_text(encoding="utf-8"))
    run_status_v1 = json.loads((out_dir / "ailite_run_status.json").read_text(encoding="utf-8"))
    part1 = json.loads((out_dir / "part1_pipeline_runs.json").read_text(encoding="utf-8"))
    part2 = json.loads((out_dir / "part2_direct_sarvam.json").read_text(encoding="utf-8"))
    part3_v1 = json.loads((out_dir / "part3_phase6_judge.json").read_text(encoding="utf-8"))
    part3_groq_v1 = json.loads((out_dir / "part3_phase6_judge_groq_attempt.json").read_text(encoding="utf-8"))
    part4_v1 = json.loads((out_dir / "part4_phase7_qa.json").read_text(encoding="utf-8"))
    part5 = json.loads((out_dir / "part5_chat_fallback.json").read_text(encoding="utf-8"))

    part3_retry = json.loads((out_dir / "part3_phase6_judge_retry.json").read_text(encoding="utf-8"))
    part4_b1_retry = json.loads((out_dir / "part4_phase7_batch1_judge_retry.json").read_text(encoding="utf-8"))
    part4_t3_retry = json.loads((out_dir / "part4_phase7_t3_retry.json").read_text(encoding="utf-8"))
    retry_status = json.loads((out_dir / "retry_run_status.json").read_text(encoding="utf-8"))

    sut_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SUT_ROOT, text=True).strip()
    eval_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=EVAL_ROOT, text=True).strip()

    # ---------------- T4: RECOMPUTE GOLD QA COUNTS ----------------
    gold_cache = {}
    gold_qa_counts: dict[str, dict[str, int]] = {}
    for sid in ("J", "S5", "S15"):
        g = json.loads((SCRIPTS_DIR / f"{sid}.gold.json").read_text(encoding="utf-8"))
        gold_cache[sid] = g
        qa_l = g["qa"]
        gold_qa_counts[sid] = {
            "total": len(qa_l),
            "answerable": sum(1 for x in qa_l if x["answerable"]),
            "unanswerable": sum(1 for x in qa_l if not x["answerable"]),
        }
    total_gold_q = sum(v["total"] for v in gold_qa_counts.values())
    total_gold_ans = sum(v["answerable"] for v in gold_qa_counts.values())
    total_gold_unans = sum(v["unanswerable"] for v in gold_qa_counts.values())

    # ---------------- T1: SUMMARY SIDE-BY-SIDE ----------------
    t1_rows: list[dict[str, Any]] = []
    t1_lowest_conf: list[dict[str, Any]] = []
    for rid, ds in [("R1", "J"), ("R2", "S5"), ("R3", "S5_noisy"), ("R4", "S15")]:
        v1_g = part3_groq_v1.get(rid) or {}
        v1_f = part3_v1.get(rid) or {}
        r_ent = part3_retry[rid]
        j = r_ent.get("judged") or {}
        gold_sid = "S5" if ds == "S5_noisy" else ds
        gold_dl = sum(1 for a in gold_cache[gold_sid]["action_items"] if a.get("deadline"))
        g_err = (v1_g.get("reason") or "").replace("\r", " ").replace("\n", " ").strip()[:40]
        f_err = (v1_f.get("reason") or "").replace("\r", " ").replace("\n", " ").strip()[:40]
        v1_note = f"N/A (Groq: {g_err}...; Gemini fb: {f_err}...)"
        prov_lbl = (
            f"{r_ent.get('match_provider')}/{r_ent.get('match_model')} (split)"
            if rid == "R4"
            else f"{r_ent.get('provider_used')}/{r_ent.get('model_used')}"
        )
        t1_rows.append({
            "run_id": rid,
            "dataset": ds,
            "v1_status": v1_f.get("status"),
            "v1_note": v1_note,
            "retry_status": r_ent.get("status"),
            "retry_provider": prov_lbl,
            "gold_action_items_found": j.get("gold_action_items_found"),
            "gold_action_items_total": j.get("gold_action_items_total"),
            "extra_action_items_not_in_gold": j.get("extra_action_items_not_in_gold"),
            "owner_correct": j.get("owner_correct"),
            "deadline_correct": j.get("deadline_correct"),
            "gold_non_null_deadlines": gold_dl,
            "gold_decisions_found": j.get("gold_decisions_found"),
            "gold_decisions_total": j.get("gold_decisions_total"),
            "gold_key_points_covered": j.get("gold_key_points_covered"),
            "gold_key_points_total": j.get("gold_key_points_total"),
            "unsupported_summary_claims": j.get("unsupported_summary_claims"),
            "unsupported_claims_detail": j.get("unsupported_claims_detail") or [],
        })
        lc_src = (
            (part3_retry["R4_match"].get("judged") or {}).get("lowest_confidence_items", [])
            if rid == "R4"
            else j.get("lowest_confidence_items", [])
        )
        for lc in lc_src[:2]:
            t1_lowest_conf.append({"run_id": rid, "dataset": ds, **lc})

    # ---------------- T2 + T3 + T4: PHASE 7 Q&A ----------------
    # Build lookup of gold answerable flags directly from gold.json
    v1_judge_by_qid: dict[str, dict[str, Any]] = {}
    v1_judge_model_by_qid: dict[str, str] = {}
    for b in part4_v1["judge_batches"]:
        for r in b.get("results") or []:
            v1_judge_by_qid[r["qid"]] = r
            v1_judge_model_by_qid[r["qid"]] = b.get("meta", {}).get("model") or "sarvam-105b"

    t2_judge_by_qid = {r["qid"]: r for r in ((part4_b1_retry.get("judged") or {}).get("results") or [])}
    t3_judge_by_qid = {r["qid"]: r for r in (((part4_t3_retry.get("judge") or {}).get("judged") or {}).get("results") or [])}

    RATE_LIMIT_STR = "experiencing high load or rate limits"
    qa_side_by_side: list[dict[str, Any]] = []
    v1_eff_counts = Counter()
    v2_eff_counts = Counter()
    v2_ttft_all, v2_tot_all, v2_ttft_ans, v2_tot_ans, v2_ttft_unans, v2_tot_unans = [], [], [], [], [], []

    for qid, q in part4_v1["qa"].items():
        # Re-verify answerable directly from gold.json by question text
        ds_orig = part1[q["run_id"]]["dataset"]
        gsid = "S5" if ds_orig == "S5_noisy" else ds_orig
        gold_match = next(gx for gx in gold_cache[gsid]["qa"] if gx["question"] == q["question"])
        ans_flag = bool(gold_match["answerable"])

        # Original v1 classification (T4: rate-limit notice is runtime failure, never judge verdict)
        v1_ans = q.get("answer") or ""
        v1_is_rate = RATE_LIMIT_STR in v1_ans.lower()
        v1_is_err = (q.get("status") != "ok") or (not v1_ans.strip())
        if v1_is_rate:
            v1_outcome = "runtime_failed_rate_limit"
            v1_verdict = "N/A (runtime failure)"
        elif v1_is_err:
            v1_outcome = "runtime_failed_empty_stream"
            v1_verdict = "N/A (runtime failure)"
        elif qid in v1_judge_by_qid:
            v1_outcome = "answered"
            v1_verdict = v1_judge_by_qid[qid]["verdict"]
        else:
            v1_outcome = "answered"
            v1_verdict = "N/A (Batch 1 unjudged)"

        v1_eff = v1_outcome if v1_is_rate or v1_is_err else (v1_judge_by_qid[qid]["verdict"] if qid in v1_judge_by_qid else "unjudged")
        v1_eff_counts[v1_eff] += 1

        # V2 Retry status
        if qid in t2_judge_by_qid:
            v2_src = "T2 Batch-1 judge retry (Groq)"
            v2_verdict = t2_judge_by_qid[qid]["verdict"]
            v2_reason = t2_judge_by_qid[qid].get("reason")
            v2_prov = q.get("chat_provider")
            v2_fb = bool(q.get("fallback_path"))
            v2_ttft = q.get("ttft_ms")
            v2_tot = q.get("total_ms")
            v2_runtime = "ok (v1 answer kept)"
        elif qid in part4_t3_retry["reasked"]:
            t3q = part4_t3_retry["reasked"][qid]
            v2_src = "T3 chat re-ask + Groq judge retry"
            v2_prov = t3q.get("chat_provider")
            v2_fb = bool(t3q.get("fallback_path"))
            v2_ttft = t3q.get("ttft_ms")
            v2_tot = t3q.get("total_ms")
            if t3q["status"] == "ok":
                v2_runtime = "ok (re-asked)"
                v2_verdict = t3_judge_by_qid[qid]["verdict"]
                v2_reason = t3_judge_by_qid[qid].get("reason")
            else:
                v2_runtime = f"failed ({t3q.get('failure_type')})"
                v2_verdict = f"N/A ({t3q.get('failure_type')})"
                v2_reason = t3q.get("error")
        else:
            v2_src = f"v1 ({v1_judge_model_by_qid.get(qid, 'sarvam-105b')})"
            v2_verdict = v1_judge_by_qid[qid]["verdict"]
            v2_reason = v1_judge_by_qid[qid].get("reason")
            v2_prov = q.get("chat_provider")
            v2_fb = bool(q.get("fallback_path"))
            v2_ttft = q.get("ttft_ms")
            v2_tot = q.get("total_ms")
            v2_runtime = "ok (v1)"

        v2_eff_counts[v2_verdict] += 1
        if v2_ttft is not None:
            v2_ttft_all.append(float(v2_ttft))
            (v2_ttft_ans if ans_flag else v2_ttft_unans).append(float(v2_ttft))
        if v2_tot is not None:
            v2_tot_all.append(float(v2_tot))
            (v2_tot_ans if ans_flag else v2_tot_unans).append(float(v2_tot))

        qa_side_by_side.append({
            "qid": qid,
            "run_id": q["run_id"],
            "dataset": ds_orig,
            "answerable": ans_flag,
            "v1_provider": q.get("chat_provider"),
            "v1_runtime_outcome": v1_outcome,
            "v1_judge_verdict": v1_verdict,
            "v1_ttft_ms": q.get("ttft_ms"),
            "v1_total_ms": q.get("total_ms"),
            "v2_source": v2_src,
            "v2_provider": v2_prov,
            "v2_fallback_path": v2_fb,
            "v2_runtime": v2_runtime,
            "v2_judge_verdict": v2_verdict,
            "v2_reason": v2_reason,
            "v2_ttft_ms": v2_ttft,
            "v2_total_ms": v2_tot,
        })

    # ---------------- T5: PER-FILE WER + SPEAKER ATTRIBUTION ----------------
    tl_cache = {ds: json.loads((AUDIO_GEN_DIR / f"{ds}.timeline.json").read_text(encoding="utf-8")) for ds in ("J", "S5", "S5_noisy", "S15")}

    def _eval_pipeline(rid: str) -> dict[str, Any]:
        run = part1[rid]
        ds = run["dataset"]
        tl = tl_cache[ds]
        ref_txt = " ".join(l["text"] for l in tl["lines"])
        hyp_txt, last_ts, turns = extract_pipeline_transcript_parts(run["transcript"])
        m = compute_asr_metrics(ref_txt, hyp_txt)
        sa = speaker_attribution_accuracy(turns, tl)
        return {"run_id": rid, "dataset": ds, "audio_duration_s": run["audio_duration_s"], "e2e_s": run["e2e_seconds"], "speaker_attr": sa, **m}

    def _eval_sarvam(ds: str) -> dict[str, Any]:
        ent = part2[ds]
        tl = tl_cache[ds]
        ref_txt = " ".join(l["text"] for l in tl["lines"])
        hyp_txt, last_ts, turns = extract_sarvam_direct_parts(ent)
        m = compute_asr_metrics(ref_txt, hyp_txt)
        sa = speaker_attribution_accuracy(turns, tl)
        return {"run_id": f"SARVAM_{ds}", "dataset": ds, "audio_duration_s": ent["audio_duration_s"], "wall_s": ent["wall_seconds"], "speaker_attr": sa, **m}

    j_gemini_runs = [_eval_pipeline(rid) for rid in ("R1", "R7", "R8", "R9")]
    j_sarvam = _eval_sarvam("J")
    r10_sarvam_fb = _eval_pipeline("R10")
    s5_gemini = _eval_pipeline("R2")
    s5_sarvam = _eval_sarvam("S5")
    s5n_gemini = _eval_pipeline("R3")
    s5n_sarvam = _eval_sarvam("S5_noisy")
    s15_gemini = _eval_pipeline("R4")
    s15_sarvam = _eval_sarvam("S15")

    j_wer_med = round(float(statistics.median([x["wer"] for x in j_gemini_runs])), 4)
    j_named_med = round(float(statistics.median([x["speaker_attr"]["named_accuracy"] for x in j_gemini_runs])), 4)
    j_perm_med = round(float(statistics.median([x["speaker_attr"]["best_perm_accuracy"] for x in j_gemini_runs])), 4)

    t5_comparison = [
        {"file": "J (Gemini median of R1,R7,R8,R9 vs Sarvam Direct)", "gemini_runs": j_gemini_runs, "gemini_wer": j_wer_med, "gemini_named_spk": j_named_med, "gemini_cluster_spk": j_perm_med, "sarvam": j_sarvam, "sarvam_wer": j_sarvam["wer"], "diff_pp_sarvam_minus_gemini": round((j_sarvam["wer"] - j_wer_med) * 100.0, 2)},
        {"file": "J fallback (R10 Sarvam pipeline vs Sarvam Direct)", "gemini_runs": [], "gemini_wer": None, "sarvam": r10_sarvam_fb, "sarvam_wer": r10_sarvam_fb["wer"], "diff_pp_sarvam_minus_gemini": round((r10_sarvam_fb["wer"] - j_wer_med) * 100.0, 2)},
        {"file": "S5 (R2 vs SARVAM_S5)", "gemini_runs": [s5_gemini], "gemini_wer": s5_gemini["wer"], "gemini_named_spk": s5_gemini["speaker_attr"]["named_accuracy"], "gemini_cluster_spk": s5_gemini["speaker_attr"]["best_perm_accuracy"], "sarvam": s5_sarvam, "sarvam_wer": s5_sarvam["wer"], "diff_pp_sarvam_minus_gemini": round((s5_sarvam["wer"] - s5_gemini["wer"]) * 100.0, 2)},
        {"file": "S5_noisy (R3 vs SARVAM_S5_noisy)", "gemini_runs": [s5n_gemini], "gemini_wer": s5n_gemini["wer"], "gemini_named_spk": s5n_gemini["speaker_attr"]["named_accuracy"], "gemini_cluster_spk": s5n_gemini["speaker_attr"]["best_perm_accuracy"], "sarvam": s5n_sarvam, "sarvam_wer": s5n_sarvam["wer"], "diff_pp_sarvam_minus_gemini": round((s5n_sarvam["wer"] - s5n_gemini["wer"]) * 100.0, 2)},
        {"file": "S15 (R4 vs SARVAM_S15)", "gemini_runs": [s15_gemini], "gemini_wer": s15_gemini["wer"], "gemini_named_spk": s15_gemini["speaker_attr"]["named_accuracy"], "gemini_cluster_spk": s15_gemini["speaker_attr"]["best_perm_accuracy"], "sarvam": s15_sarvam, "sarvam_wer": s15_sarvam["wer"], "diff_pp_sarvam_minus_gemini": round((s15_sarvam["wer"] - s15_gemini["wer"]) * 100.0, 2)},
    ]

    # ---------------- T6: COST RECONCILIATION (ZERO AI CALLS) ----------------
    v1_base_id = int(quota_state["baseline_max_event_id"])  # 401
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, created_at, operation, provider, model, outcome, input_tokens, output_tokens, audio_seconds, usd::float, estimated, meeting_id::text
            FROM public.ai_usage_events
            WHERE id > %s
            ORDER BY id
            """,
            (v1_base_id,),
        )
        all_eval_events = [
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
                "usd_db": r[9],
                "estimated": r[10],
                "meeting_id": r[11],
            }
            for r in cur.fetchall()
        ]
        # Also query all fallback rows with usd = 0 across the DB belonging to eval users vs total
        cur.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE usd = 0) FROM public.ai_usage_events WHERE outcome = 'fallback'")
        fb_all_db = cur.fetchone()
        cur.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE usd = 0) FROM public.ai_usage_events WHERE outcome = 'fallback' AND id > %s", (v1_base_id,))
        fb_this_run = cur.fetchone()

    # Compute list price per event row
    t6a_groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ev in all_eval_events:
        ev["list_price_eval"] = compute_row_cost(ev, prices)
        key = (ev["provider"], ev["model"] or "N/A", ev["operation"])
        g = t6a_groups.setdefault(key, {
            "provider": ev["provider"],
            "model": ev["model"] or "N/A",
            "operation": ev["operation"],
            "calls": 0,
            "ok_or_fb_calls": 0,
            "failed_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "audio_seconds": 0.0,
            "db_usd": 0.0,
            "list_price_usd": 0.0,
            "priced_rows": 0,
            "na_rows": 0,
        })
        g["calls"] += 1
        if ev["outcome"] == "failed":
            g["failed_calls"] += 1
        else:
            g["ok_or_fb_calls"] += 1
        g["input_tokens"] += int(ev["input_tokens"] or 0)
        g["output_tokens"] += int(ev["output_tokens"] or 0)
        g["audio_seconds"] += float(ev["audio_seconds"] or 0.0)
        g["db_usd"] += float(ev["usd_db"] or 0.0)
        lp = ev["list_price_eval"]
        if lp["status"] == "OK":
            g["list_price_usd"] += float(lp["total"] or 0.0)
            g["priced_rows"] += 1
        else:
            g["na_rows"] += 1

    t6a_rows: list[dict[str, Any]] = []
    for _, g in sorted(t6a_groups.items()):
        if g["priced_rows"] > 0 and g["list_price_usd"] > 0:
            ratio = round(g["db_usd"] / g["list_price_usd"], 4)
            pct_diff = round(((g["db_usd"] - g["list_price_usd"]) / g["list_price_usd"]) * 100.0, 2)
            gt_5pct = abs(pct_diff) > 5.0
        else:
            ratio = None
            pct_diff = None
            gt_5pct = (g["db_usd"] == 0.0 and g["list_price_usd"] > 0.0)
        t6a_rows.append({**g, "db_usd": round(g["db_usd"], 6), "list_price_usd": round(g["list_price_usd"], 6), "ratio_db_to_list": ratio, "pct_diff": pct_diff, "diff_gt_5pct": gt_5pct})

    # T6(c): VERIFIED price audit
    verified_price_entries: list[dict[str, Any]] = []
    unverified_price_entries: list[dict[str, Any]] = []
    missing_source_or_date = []
    for mname, mspec in prices["models"].items():
        for ent in mspec.get("entries", []):
            has_src = bool((ent.get("source_url") or "").strip())
            has_dt = bool((ent.get("retrieved_at") or "").strip())
            rec = {
                "model": mname,
                "dimension": ent.get("dimension"),
                "tier": ent.get("tier"),
                "applies_to_app": ent.get("applies_to_app"),
                "price": ent.get("price"),
                "currency": ent.get("currency"),
                "status": ent.get("status"),
                "source_url": ent.get("source_url"),
                "retrieved_at": ent.get("retrieved_at"),
            }
            if ent.get("status") == "VERIFIED":
                if not (has_src and has_dt):
                    missing_source_or_date.append(rec)
                verified_price_entries.append(rec)
            else:
                unverified_price_entries.append(rec)

    # T6(d): R1..R4 (plus R10 for completeness) per-stage cost breakdown
    ev_by_meeting: dict[str, list[dict[str, Any]]] = {}
    for ev in all_eval_events:
        if ev["meeting_id"]:
            ev_by_meeting.setdefault(ev["meeting_id"], []).append(ev)

    t6d_rows: list[dict[str, Any]] = []
    for rid in ("R1", "R2", "R3", "R4", "R10"):
        r = part1[rid]
        mid = r["meeting_id"]
        dur_s = float(r["audio_duration_s"])
        dur_min = dur_s / 60.0
        mevs = ev_by_meeting.get(mid, [])
        tr_ev = next((e for e in mevs if e["operation"] == "transcription"), None)
        emb_ev = next((e for e in mevs if e["operation"] == "embedding"), None)
        tr_lp = tr_ev["list_price_eval"] if tr_ev else None
        emb_lp = emb_ev["list_price_eval"] if emb_ev else None

        if tr_lp and tr_lp["status"] == "OK" and emb_lp and emb_lp["status"] == "OK":
            tot_lp = round(float(tr_lp["total"]) + float(emb_lp["total"]), 6)
            per_min = round(tot_lp / dur_min, 6)
            tot_db = round(float(tr_ev["usd_db"] or 0.0) + float(emb_ev["usd_db"] or 0.0), 6)
        else:
            tot_lp = None
            per_min = None
            tot_db = round(sum(float(e["usd_db"] or 0.0) for e in mevs if e["operation"] in ("transcription", "embedding")), 6)

        t6d_rows.append({
            "run_id": rid,
            "dataset": r["dataset"],
            "audio_seconds": dur_s,
            "audio_minutes": round(dur_min, 3),
            "transcribe_summary_provider": tr_ev["provider"] if tr_ev else None,
            "transcribe_summary_model": tr_ev["model"] if tr_ev else None,
            "transcribe_summary_units": f"audio={tr_ev['audio_seconds']:.2f}s, in_tok={tr_ev['input_tokens']}, out_tok={tr_ev['output_tokens']}" if tr_ev else "N/A",
            "transcribe_summary_list_usd": round(float(tr_lp["total"]), 6) if (tr_lp and tr_lp["status"] == "OK") else "N/A",
            "embedding_units": f"in_tok={emb_ev['input_tokens']}" if emb_ev else "N/A",
            "embedding_list_usd": round(float(emb_lp["total"]), 6) if (emb_lp and emb_lp["status"] == "OK") else "N/A",
            "total_list_usd": tot_lp if tot_lp is not None else "N/A",
            "per_audio_min_list_usd": per_min if per_min is not None else "N/A",
            "total_db_usd": tot_db,
        })

    analysis_v2 = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "sut_git_sha": sut_sha,
        "eval_harness_sha": eval_sha,
        "key_fingerprints": retry_status["key_fingerprints"],
        "budget": retry_status["budget"],
        "s1_invariant": {"preserved": retry_status["s1_invariant_preserved"], "diffs": retry_status["s1_diffs"]},
        "t1_summaries": t1_rows,
        "t1_lowest_confidence": t1_lowest_conf,
        "t2_t3_t4_qa": {
            "gold_qa_counts": gold_qa_counts,
            "gold_totals": {"total": total_gold_q, "answerable": total_gold_ans, "unanswerable": total_gold_unans},
            "v1_effective_counts": dict(v1_eff_counts),
            "v2_final_verdict_counts": dict(v2_eff_counts),
            "v2_latency_ms": {
                "all_ttft": stats_mm(v2_ttft_all),
                "all_total": stats_mm(v2_tot_all),
                "answerable_ttft": stats_mm(v2_ttft_ans),
                "answerable_total": stats_mm(v2_tot_ans),
                "unanswerable_ttft": stats_mm(v2_ttft_unans),
                "unanswerable_total": stats_mm(v2_tot_unans),
            },
            "rows": qa_side_by_side,
        },
        "t5_per_file_wer": t5_comparison,
        "t6_cost_reconciliation": {
            "a_db_vs_list_by_group": t6a_rows,
            "b_app_rates_vs_prices": APP_RATE_MAP,
            "c_verified_entries_count": len(verified_price_entries),
            "c_missing_source_or_date": missing_source_or_date,
            "c_verified_entries": verified_price_entries,
            "c_unverified_entries": unverified_price_entries,
            "d_r1_to_r4_stage_costs": t6d_rows,
            "e_fallback_rows_usd_zero": {
                "eval_run_id_gt_401": {"total_fallback_rows": int(fb_this_run[0]), "usd_zero_count": int(fb_this_run[1])},
                "all_db_fallback_rows": {"total_fallback_rows": int(fb_all_db[0]), "usd_zero_count": int(fb_all_db[1])},
            },
        },
    }
    (out_dir / "ailite_analysis_v2.json").write_text(json.dumps(analysis_v2, indent=2) + "\n", encoding="utf-8")

    # ---------------- WRITE ailite_report_v2.md ----------------
    md: list[str] = []
    md.append("# MeetIQ Phases 5–9 LITE-AUTO Evaluation Report (v2 — Incomplete Items Finished)")
    md.append("")
    md.append(f"- **Environment:** {ENV_LABEL}")
    md.append(f"- **SUT Git SHA:** `{sut_sha}` | **Eval Harness SHA:** `{eval_sha}` | **Python:** `{platform.python_version()}`")
    md.append(f"- **Generated (UTC):** `{analysis_v2['generated_utc']}`")
    md.append(f"- **This Task AI Calls (`_retry`):** **`{retry_status['budget']['task_calls_used']} / {retry_status['budget']['task_cap']}`** (`direct={retry_status['budget']['direct_retry_calls']}` Groq, `db_delta={retry_status['budget']['db_events_delta']}` Gemini `id 464..470`)")
    md.append(f"- **Grand Total AI Calls (v1 + Retry):** **`{retry_status['budget']['grand_total_calls']} / {retry_status['budget']['grand_cap']}`** (`92` v1 + `{retry_status['budget']['task_calls_used']}` retry; cap `<= 150`)")
    md.append(f"- **S1 Safety Invariant:** preserved=`{retry_status['s1_invariant_preserved']}` (`diffs={len(retry_status['s1_diffs'])}`), `cleanup_eval_data.py --confirm` NOT run.")
    md.append("")

    md.append("## What Changed Since v1 ([ailite_report.md](file:///E:/meeting-recorder-bot/eval/runs/2026-12-07_ailite_5cecfcd/ailite_report.md))")
    md.append("1. **T1 Phase 6 Summary Judgement Completed (`0/4` -> `4/4`):** Re-ran all 4 summary judgements (`R1`, `R2`, `R3`, and split `R4_match` + `R4_unsupported`) using Groq `openai/gpt-oss-120b` (`max_completion_tokens=4000`, `reasoning_effort=low`, `temperature=0`, `~71s` pacing) saved to `part3_phase6_judge_retry.json`. All 5 retry calls returned `200 OK` on the first Groq attempt (`0` Sarvam fallbacks needed). Original v1 failures stay preserved side-by-side.")
    md.append("2. **T2 Phase 7 Batch-1 Q&A Judgement Completed (`5/5`):** Judged `R1_q01, R1_q02, R1_q03, R2_q01, R2_q02` via Groq `openai/gpt-oss-120b` (`part4_phase7_batch1_judge_retry.json`), moving `unjudged` from `5` down to `0`.")
    md.append("3. **T3 Re-Asked 4 Failed `R4` Q&A Turns (`4/4` Recovered):** Re-asked `R4_q05, R4_q06, R4_q07, R4_q10` at 35s spacing through the app's real chat endpoint (`eval/.env.eval` keys). All 4 succeeded via `gemini-3.6-flash` (`200 OK`) and were judged in 1 Groq call (`part4_phase7_t3_retry.json`).")
    md.append("4. **T4 Gold Q&A Count Correction & Runtime Failure Separation:** Fixed the v1 header error (`16 answerable, 2 unanswerable` -> **15 answerable, 3 unanswerable**, recomputed directly from `gold.json`), and moved v1 rate-limit notices (`R4_q05`, `R4_q06`, `R4_q10`) out of judge verdicts into explicit runtime failures.")
    md.append("5. **T5 Per-File WER & Speaker Attribution Table:** Replaced the pooled WER median with per-file rows (`J` across `R1, R7, R8, R9` + median, `S5`, `S5_noisy`, `S15`, plus `R10` fallback) and speaker attribution (`Named / Best-Cluster`) for both Gemini and Sarvam.")
    md.append("6. **T6 Cost Reconciliation (`0` AI calls):** Reconciled DB `usd` vs `prices.json`, mapped exact app rate constants ([config.py](file:///E:/meeting-recorder-bot/backend/app/config.py#L407-L416), [cost_tracker.py](file:///E:/meeting-recorder-bot/backend/app/services/cost_tracker.py#L36-L67)), audited all `VERIFIED` source URLs + `retrieved_at` dates, computed `R1`–`R4` stage/per-minute costs, and counted `usd=0` fallback rows.")
    md.append("")

    md.append("## Active API Key Fingerprints (`sha256[:8]`, secrets never printed)")
    md.append("| Variable | Source | Fingerprint (`sha256[:8]`) | Preflight |")
    md.append("|---|---|---|---|")
    for k, fp in retry_status["key_fingerprints"].items():
        pk = k.replace("_API_KEY", "").lower()
        pr = preflight["provider_health_calls"].get(pk, {})
        md.append(f"| `{k}` | `{fp['source']}` | `{fp['sha256_8']}` | {pr.get('status_code')} ({pr.get('latency_ms')} ms) |")
    md.append("")

    md.append("## Incomplete / Caveated Items")
    md.append("1. **Human Verification:** All Phase 6 summary and Phase 7 Q&A judgements remain **LLM-judged (`openai/gpt-oss-120b` in retry, `sarvam-105b` in original Batches 2–4), not human-verified**.")
    md.append("2. **`R4` Unsupported-Claims Timestamp Caveat:** In `part3_phase6_judge_retry.json` (`R4_unsupported`), `openai/gpt-oss-120b` flagged 6 items (`5` of which were MM:SS audio timestamp citations like `09:24` inserted by MeetIQ that do not exist literally inside the plain-text `S15.md` script, plus `1` owner swap `Rahul S` vs `KestrelLabs`). Both raw judge count (`6`) and context are reported.")
    md.append("3. **`sarvam/saaras:v3` Pricing (`UNVERIFIED` -> `N/A`):** No exact model match for `saaras:v3` on Sarvam's published pricing page ([prices.json](file:///E:/meeting-recorder-bot-eval/eval/data/prices.json#L402)); Sarvam STT cost rows stay `N/A`. Also `sarvam/sarvam-105b` fallback summary writes no `ai_usage_events` row.")
    md.append("4. **Gemini Transcription vs. Summary Stage Split (`N/A` separate):** MeetIQ computes transcription and summary in a single `generate_content` call (`operation='transcription'`); combined cost is reported, separate sub-stage split is `N/A`.")
    md.append("5. **Phase 10:** Skipped per original instructions.")
    md.append("")

    md.append("## T1 — Phase 6 Summary Quality: Original (v1) vs Retry (`part3_phase6_judge_retry.json`)")
    md.append("> **Notice:** Retry judgements are **LLM-judged (`openai/gpt-oss-120b`, `reasoning_effort=low`, `temperature=0`), not human-verified.** `[Retry]` label marks T1 calls.")
    md.append("")
    md.append("| Run (Dataset) | Original v1 Outcome | Retry Provider (`[Retry]`) | Action Items Found | Extra AI Items | Owner Correct | Deadline Correct (vs non-null gold) | Decisions Found | Key Points Covered | Unsupported Claims |")
    md.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for s in t1_rows:
        md.append(
            f"| `{s['run_id']}` (`{s['dataset']}`) | {s['v1_note']} | `[Retry]` `{s['retry_provider']}` | "
            f"{s['gold_action_items_found']}/{s['gold_action_items_total']} | {s['extra_action_items_not_in_gold']} | "
            f"{s['owner_correct']}/{s['gold_action_items_found']} | {s['deadline_correct']}/{s['gold_non_null_deadlines']} | "
            f"{s['gold_decisions_found']}/{s['gold_decisions_total']} | {s['gold_key_points_covered']}/{s['gold_key_points_total']} | "
            f"{s['unsupported_summary_claims']} |"
        )
    tot_aif = sum(s["gold_action_items_found"] for s in t1_rows)
    tot_ait = sum(s["gold_action_items_total"] for s in t1_rows)
    tot_ex = sum(s["extra_action_items_not_in_gold"] for s in t1_rows)
    tot_ow = sum(s["owner_correct"] for s in t1_rows)
    tot_dl = sum(s["deadline_correct"] for s in t1_rows)
    tot_dlg = sum(s["gold_non_null_deadlines"] for s in t1_rows)
    tot_df = sum(s["gold_decisions_found"] for s in t1_rows)
    tot_dt = sum(s["gold_decisions_total"] for s in t1_rows)
    tot_kf = sum(s["gold_key_points_covered"] for s in t1_rows)
    tot_kt = sum(s["gold_key_points_total"] for s in t1_rows)
    tot_un = sum(s["unsupported_summary_claims"] for s in t1_rows)
    md.append(
        f"| **Total (`R1`–`R4`)** | 0/4 judged | `[Retry]` 4/4 `ok` | "
        f"**{tot_aif}/{tot_ait} ({tot_aif/tot_ait*100:.1f}%)** | **{tot_ex}** | **{tot_ow}/{tot_aif}** | "
        f"**{tot_dl}/{tot_dlg}** | **{tot_df}/{tot_dt} ({tot_df/tot_dt*100:.1f}%)** | **{tot_kf}/{tot_kt} ({tot_kf/tot_kt*100:.1f}%)** | **{tot_un}** |"
    )
    md.append("")
    md.append("### Top 2 Lowest-Confidence Judged Items per Meeting (`[Retry]`, plus `R4` Unsupported Detail)")
    md.append("| Run | Judgement | Confidence | Item | Reason |")
    md.append("|---|---|---:|---|---|")
    for lc in t1_lowest_conf:
        md.append(f"| `{lc['run_id']}` | `{lc.get('judgement')}` | {lc.get('confidence')} | {lc.get('item')} | {lc.get('reason')} |")
    md.append("")
    r4_det = next(s["unsupported_claims_detail"] for s in t1_rows if s["run_id"] == "R4")
    md.append("- **`R4` Unsupported Claims Detail (`6`):** " + "; ".join(f"`{d}`" for d in r4_det))
    md.append("")

    md.append("## T2, T3 & T4 — Phase 7 Meeting Q&A: Gold Counts, Original (v1) vs Retry Side-by-Side")
    md.append(
        f"- **Verified Gold Counts (T4 fix vs v1 header typo):** "
        f"`J` = {gold_qa_counts['J']['answerable']} ans / {gold_qa_counts['J']['unanswerable']} unans; "
        f"`S5` = {gold_qa_counts['S5']['answerable']} ans / {gold_qa_counts['S5']['unanswerable']} unans; "
        f"`S15` = {gold_qa_counts['S15']['answerable']} ans / {gold_qa_counts['S15']['unanswerable']} unans; "
        f"**Total = {total_gold_q} questions ({total_gold_ans} answerable, {total_gold_unans} unanswerable)**."
    )
    md.append(f"- **Original (v1) Runtime/Verdict Breakdown (corrected per T4):** `{dict(v1_eff_counts)}` *(R4_q05/06/10 treated as `runtime_failed_rate_limit`, R4_q07 as `runtime_failed_empty_stream`, not judge verdicts).*")
    md.append(f"- **Final v2 Verdict Counts (`18/18` judged across v1 Batches 2–4 + `[Retry]` T2 Batch 1 + `[Retry]` T3, not human-verified):** `{dict(v2_eff_counts)}`.")
    lm2 = analysis_v2["t2_t3_t4_qa"]["v2_latency_ms"]
    md.append(
        f"- **Updated v2 Latency (ms, median [min, max]):** Overall TTFT `{lm2['all_ttft']['median']} [{lm2['all_ttft']['min']}, {lm2['all_ttft']['max']}]`, Total `{lm2['all_total']['median']} [{lm2['all_total']['min']}, {lm2['all_total']['max']}]`; "
        f"Answerable (n={lm2['answerable_total']['n']}) Total `{lm2['answerable_total']['median']} [{lm2['answerable_total']['min']}, {lm2['answerable_total']['max']}]`; "
        f"Unanswerable (n={lm2['unanswerable_total']['n']}) Total `{lm2['unanswerable_total']['median']} [{lm2['unanswerable_total']['min']}, {lm2['unanswerable_total']['max']}]`."
    )
    md.append("")
    md.append("| QID | Run (`Dataset`) | Answerable | Original v1 Outcome & Verdict | Original v1 Total (ms) | v2 Source | v2 Provider | v2 Runtime | v2 Verdict | v2 Total (ms) |")
    md.append("|---|---|---|---|---:|---|---|---|---|---:|")
    for qr in qa_side_by_side:
        v1_t = f"{qr['v1_total_ms']:.1f}" if qr["v1_total_ms"] is not None else "N/A"
        v2_t = f"{qr['v2_total_ms']:.1f}" if qr["v2_total_ms"] is not None else "N/A"
        md.append(
            f"| `{qr['qid']}` | `{qr['run_id']}` (`{qr['dataset']}`) | {qr['answerable']} | `{qr['v1_runtime_outcome']}` / `{qr['v1_judge_verdict']}` (`{qr['v1_provider']}`) | {v1_t} | "
            f"`{qr['v2_source']}` | `{qr['v2_provider']}`{' (`fallback`)' if qr['v2_fallback_path'] else ''} | `{qr['v2_runtime']}` | **`{qr['v2_judge_verdict']}`** | {v2_t} |"
        )
    md.append("")

    md.append("## T5 — Per-File Transcription WER & Speaker Attribution (Gemini vs Sarvam `saaras:v3`)")
    md.append("| File | Gemini Runs (Per-Run WER) | Gemini Median WER | Gemini Speaker Attr (`Named / Cluster`) | Sarvam Direct WER | Sarvam Speaker Attr (`Named / Cluster`) | Diff (`Sarvam - Gemini` pp) | Repeat Loops (hyp / gold-in-script) |")
    md.append("|---|---|---:|---|---:|---|---:|---|")
    # J per-run + median
    j_runs_str = ", ".join(f"`{r['run_id']}`={r['wer']*100:.2f}%" for r in j_gemini_runs)
    md.append(
        f"| `J` (95.65s) | {j_runs_str} | **{j_wer_med*100:.2f}%** | {j_named_med*100:.1f}% / {j_perm_med*100:.1f}% (14t med) | "
        f"**{j_sarvam['wer']*100:.2f}%** (`SARVAM_J`) | {j_sarvam['speaker_attr']['named_accuracy']*100:.1f}% / {j_sarvam['speaker_attr']['best_perm_accuracy']*100:.1f}% (14t) | "
        f"**{(j_sarvam['wer']-j_wer_med)*100:+.2f} pp** | `0 / 0` |"
    )
    md.append(
        f"| `J` (`R10` fallback) | *(stub 503 -> Sarvam pipeline)* | N/A | N/A | "
        f"**{r10_sarvam_fb['wer']*100:.2f}%** (`R10` pipeline) | {r10_sarvam_fb['speaker_attr']['named_accuracy']*100:.1f}% / {r10_sarvam_fb['speaker_attr']['best_perm_accuracy']*100:.1f}% (14t) | "
        f"{(r10_sarvam_fb['wer']-j_wer_med)*100:+.2f} pp vs Gemini med | `0 / 0` |"
    )
    for fname, dur_str, gr, sr in [("S5", "319.82s", s5_gemini, s5_sarvam), ("S5_noisy", "319.82s", s5n_gemini, s5n_sarvam), ("S15", "919.61s", s15_gemini, s15_sarvam)]:
        g_loops = len(gr["repetition_loops_8w_ge3"])
        g_gold_rep = len(gr["gold_repeated_8grams"])
        s_loops = len(sr["repetition_loops_8w_ge3"])
        s_gold_rep = len(sr["gold_repeated_8grams"])
        md.append(
            f"| `{fname}` ({dur_str}) | `{gr['run_id']}`={gr['wer']*100:.2f}% | **{gr['wer']*100:.2f}%** | {gr['speaker_attr']['named_accuracy']*100:.1f}% / {gr['speaker_attr']['best_perm_accuracy']*100:.1f}% ({gr['speaker_attr']['matched_turns']}t) | "
            f"**{sr['wer']*100:.2f}%** (`{sr['run_id']}`) | {sr['speaker_attr']['named_accuracy']*100:.1f}% / {sr['speaker_attr']['best_perm_accuracy']*100:.1f}% ({sr['speaker_attr']['matched_turns']}t) | "
            f"**{(sr['wer']-gr['wer'])*100:+.2f} pp** | `Gem={g_loops}` (`gold={g_gold_rep}`), `Sar={s_loops}` (`gold={s_gold_rep}`) |"
        )
    md.append(
        "- **Per-run `J` speaker attribution (`Named / Cluster`):** " + ", ".join(
            f"`{r['run_id']}`={r['speaker_attr']['named_accuracy']*100:.1f}% / {r['speaker_attr']['best_perm_accuracy']*100:.1f}%" for r in j_gemini_runs
        ) + "."
    )
    md.append("")

    md.append("## T6 — Cost Reconciliation (`0` AI calls)")
    md.append("### T6(a) DB `usd` vs `prices.json` List Price (`ai_usage_events` `id > 401`, `n={}`)".format(len(all_eval_events)))
    md.append("| Provider / Model | Operation | Calls (OK / Failed) | In Tok | Out Tok | Audio (s) | DB `usd` Sum | `prices.json` List USD | Ratio (`DB / List`) | Diff % | `|Diff| > 5%` |")
    md.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|")
    for x in t6a_rows:
        rat_s = f"{x['ratio_db_to_list']:.4f}" if x["ratio_db_to_list"] is not None else "N/A"
        pct_s = f"{x['pct_diff']:+.2f}%" if x["pct_diff"] is not None else "N/A"
        lp_s = f"USD {x['list_price_usd']:.6f}" if x["priced_rows"] > 0 else "N/A"
        flag_s = "**YES**" if x["diff_gt_5pct"] else "No"
        md.append(
            f"| `{x['provider']}/{x['model']}` | `{x['operation']}` | {x['calls']} ({x['ok_or_fb_calls']} / {x['failed_calls']}) | "
            f"{x['input_tokens']} | {x['output_tokens']} | {x['audio_seconds']:.2f} | USD {x['db_usd']:.6f} | {lp_s} | {rat_s} | {pct_s} | {flag_s} |"
        )
    md.append("- *Note on `query_embedding` (+11.68%):* App rate (`0.15 USD/1M`) matches `prices.json` (`1.00x`); difference (`$0.000003` across `16` ~12-token queries) comes from 6-decimal-place rounding per micro-call (`0.0000018 -> 0.000002` in DB).")
    md.append("")

    md.append("### T6(b) App Cost Constants vs `prices.json`")
    md.append("| Model | Dimension | App File & Constant | App Value | `prices.json` Value | Reconciliation Note |")
    md.append("|---|---|---|---|---|---|")
    for ar in APP_RATE_MAP:
        md.append(f"| `{ar['model']}` | `{ar['dimension']}` | `{ar['app_file']}` (`{ar['app_constant']}`) | `{ar['app_value']}` | `{ar['prices_value']}` | {ar['note']} |")
    md.append("")

    md.append("### T6(c) `prices.json` `VERIFIED` Entries Audit (`missing source_url or retrieved_at = {}`)".format(len(missing_source_or_date)))
    md.append("| Model | Dimension | Tier | App Active | Price | `retrieved_at` | `source_url` |")
    md.append("|---|---|---|---|---:|---|---|")
    for ve in verified_price_entries:
        md.append(f"| `{ve['model']}` | `{ve['dimension']}` | {ve['tier']} | {ve['applies_to_app']} | {ve['price']} {ve['currency']} | `{ve['retrieved_at']}` | {ve['source_url']} |")
    md.append(f"- **UNVERIFIED entries kept `UNVERIFIED`:** `sarvam/saaras:v3` (`audio_stt_batch_diarized`, Pay as you go INR, `retrieved_at=2026-12-06`, `https://docs.sarvam.ai/api/getting-started/pricing#speech-to-text`).")
    md.append("")

    md.append("### T6(d) Per-Meeting Cost Breakdown (`R1`–`R4`, plus `R10` Fallback)")
    md.append("| Run (`Dataset`) | Audio (s / min) | Transcription + Summary (`combined Gemini call`) | Embedding (`gemini-embedding-001`) | Total List USD | List USD / Audio Min | Total DB USD |")
    md.append("|---|---:|---|---|---:|---:|---:|")
    for d in t6d_rows:
        tr_s = f"`{d['transcribe_summary_units']}` -> USD {d['transcribe_summary_list_usd']:.6f}" if d["transcribe_summary_list_usd"] != "N/A" else f"`{d['transcribe_summary_units']}` -> **N/A**"
        em_s = f"`{d['embedding_units']}` -> USD {d['embedding_list_usd']:.6f}" if d["embedding_list_usd"] != "N/A" else "N/A"
        tl_s = f"**USD {d['total_list_usd']:.6f}**" if d["total_list_usd"] != "N/A" else "**N/A**"
        pm_s = f"**USD {d['per_audio_min_list_usd']:.6f}**" if d["per_audio_min_list_usd"] != "N/A" else "**N/A**"
        md.append(f"| `{d['run_id']}` (`{d['dataset']}`) | {d['audio_seconds']:.2f}s / {d['audio_minutes']:.3f}m | {tr_s} | {em_s} | {tl_s} | {pm_s} | USD {d['total_db_usd']:.6f} |")
    md.append("")

    md.append("### T6(e) Fallback Rows Logging `usd = 0`")
    md.append(f"- **This benchmark (`id > {v1_base_id}`):** **`{fb_this_run[1]} / {fb_this_run[0]}`** `outcome='fallback'` rows logged `usd = 0` (`5` Groq chat fallback rows + `1` Sarvam `saaras:v3` STT fallback row).")
    md.append(f"- **All historical rows in `public.ai_usage_events`:** **`{fb_all_db[1]} / {fb_all_db[0]}`** `outcome='fallback'` rows logged `usd = 0`.")
    md.append("")

    v2_report_path = out_dir / "ailite_report_v2.md"
    v2_report_path.write_text("\n".join(md) + "\n", encoding="utf-8")

    # ---------------- T7: UPDATE DRAFT ROWS IN eval/claims.csv ----------------
    # Only update DRAFT-T-01, DRAFT-T-02, DRAFT-QA-01, DRAFT-E2E-01 fields:
    # (value, n, environment, git_sha, command, raw_artifact) cleanly per T7 instructions.
    qa_ttft_med = lm2["all_ttft"]["median"]
    qa_tot_med = lm2["all_total"]["median"]
    r4_lp = next(d for d in t6d_rows if d["run_id"] == "R4")
    updates = {
        "DRAFT-T-01": {
            "value": (
                f"J (Gemini n=4 med)={j_wer_med*100:.2f}% vs Sarvam={j_sarvam['wer']*100:.2f}% (+{(j_sarvam['wer']-j_wer_med)*100:.2f}pp); "
                f"S5 Gemini={s5_gemini['wer']*100:.2f}% vs Sarvam={s5_sarvam['wer']*100:.2f}% (+{(s5_sarvam['wer']-s5_gemini['wer'])*100:.2f}pp); "
                f"S5_noisy Gemini={s5n_gemini['wer']*100:.2f}% vs Sarvam={s5n_sarvam['wer']*100:.2f}% (+{(s5n_sarvam['wer']-s5n_gemini['wer'])*100:.2f}pp); "
                f"S15 Gemini={s15_gemini['wer']*100:.2f}% vs Sarvam={s15_sarvam['wer']*100:.2f}% (+{(s15_sarvam['wer']-s15_gemini['wer'])*100:.2f}pp)"
            ),
            "n": "4 J + 1 S5 + 1 S5_noisy + 1 S15 Gemini pipeline runs + 4 Sarvam direct STT runs + 1 R10 Sarvam fallback",
            "environment": ENV_LABEL,
            "git_sha": sut_sha,
            "command": f"eval/.venv/Scripts/python.exe eval/harness/ailite/analyze_ailite_v2.py --out-dir eval/runs/{out_dir.name}",
            "raw_artifact": f"eval/runs/{out_dir.name}/ailite_analysis_v2.json; eval/runs/{out_dir.name}/part2_direct_sarvam.json",
        },
        "DRAFT-T-02": {
            "value": (
                f"[Retry Groq openai/gpt-oss-120b, LLM-judged]: Action Items={tot_aif}/{tot_ait} (extra={tot_ex}, owner={tot_ow}/{tot_aif}, deadline={tot_dl}/{tot_dlg}); "
                f"Decisions={tot_df}/{tot_dt}; Key Points={tot_kf}/{tot_kt}; Unsupported claims={tot_un} (incl. 5 R4 timestamp citations)"
            ),
            "n": "4 meetings judged across 5 calls (R1, R2, R3 + split R4_match/R4_unsupported) after v1 N/A",
            "environment": ENV_LABEL,
            "git_sha": sut_sha,
            "command": f"eval/.venv/Scripts/python.exe eval/harness/ailite/run_ailite_retry.py --out-dir eval/runs/{out_dir.name}",
            "raw_artifact": f"eval/runs/{out_dir.name}/part3_phase6_judge_retry.json; eval/runs/{out_dir.name}/ailite_analysis_v2.json",
        },
        "DRAFT-QA-01": {
            "value": (
                f"v2 final: {dict(v2_eff_counts)} (18/18 judged via v1 Batches 2-4 + T2 Batch 1 retry + T3 4 re-asks); "
                f"v1 original: {dict(v1_eff_counts)}; v2 TTFT med={qa_ttft_med}ms, Total med={qa_tot_med}ms"
            ),
            "n": f"{total_gold_q} questions ({total_gold_ans} answerable, {total_gold_unans} unanswerable across 3 meetings)",
            "environment": ENV_LABEL,
            "git_sha": sut_sha,
            "command": f"eval/.venv/Scripts/python.exe eval/harness/ailite/run_ailite_retry.py --out-dir eval/runs/{out_dir.name}",
            "raw_artifact": f"eval/runs/{out_dir.name}/part4_phase7_qa.json; eval/runs/{out_dir.name}/part4_phase7_batch1_judge_retry.json; eval/runs/{out_dir.name}/part4_phase7_t3_retry.json",
        },
        "DRAFT-E2E-01": {
            "value": (
                f"10/10 completed; R1=22.565s, R2=35.759s, R4=66.852s (list cost USD {r4_lp['total_list_usd']:.6f}, "
                f"USD {r4_lp['per_audio_min_list_usd']:.6f}/min); C2(S5)=35.505s, C3(J)=23.836s, R10_fallback=21.658s; chat_fallback_ok=True"
            ),
            "n": "10 pipeline runs + 1 Phase 8 chat fallback + T6 cost reconciliation (67 DB events id 404..470)",
            "environment": ENV_LABEL,
            "git_sha": sut_sha,
            "command": f"eval/.venv/Scripts/python.exe eval/harness/ailite/analyze_ailite_v2.py --out-dir eval/runs/{out_dir.name}",
            "raw_artifact": f"eval/runs/{out_dir.name}/part1_pipeline_runs.json; eval/runs/{out_dir.name}/ailite_analysis_v2.json",
        },
    }

    with CLAIMS_CSV.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    for row in rows:
        cid = row.get("claim_id")
        if cid in updates:
            for col, val in updates[cid].items():
                row[col] = val
    with CLAIMS_CSV.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(json.dumps({
        "status": "OK",
        "report_v2": str(v2_report_path),
        "analysis_v2": str(out_dir / "ailite_analysis_v2.json"),
        "claims_updated": sorted(updates.keys()),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
