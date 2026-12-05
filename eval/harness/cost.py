"""Harness-only AI cost calculation from eval/data/prices.json (Phase 0 closeout A4).

Never modifies application code or ai_usage_events rows.
Returns 'N/A' whenever a required unit price in prices.json is null.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PRICES_PATH = ROOT / "eval" / "data" / "prices.json"

# Excludes legacy pre-benchmark rows created before Phase 0 began.
EVAL_COST_CUTOFF = "2026-12-05T18:00:00+00:00"


def load_prices(path: Path = DEFAULT_PRICES_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_iso(ts: Any) -> Optional[datetime]:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    text = str(ts).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def compute_row_cost_usd(row: dict[str, Any], prices: Optional[dict[str, Any]] = None) -> float | str:
    """Compute USD cost for one ai_usage_events row, or 'N/A' if price/units are unavailable."""
    table = prices if prices is not None else load_prices()
    provider = row.get("provider")
    model = row.get("model")
    if not provider or not model:
        return "N/A"

    entry = (table.get("models") or {}).get(f"{provider}/{model}")
    if not entry:
        return "N/A"

    task = row.get("task") or row.get("operation")
    in_tok = row.get("input_tokens")
    out_tok = row.get("output_tokens")
    audio_sec = row.get("audio_seconds")

    # Audio-billed models (e.g. sarvam/saaras:v3)
    if "audio" in entry and task == "transcription":
        rate = (entry["audio"] or {}).get("price")
        if rate is None or audio_sec is None:
            return "N/A"
        return round((float(audio_sec) / 3600.0) * float(rate), 8)

    # Embedding-only models
    if "input" in entry and "output" not in entry:
        rate = (entry["input"] or {}).get("price")
        if rate is None or in_tok is None:
            return "N/A"
        return round((float(in_tok) / 1_000_000.0) * float(rate), 8)

    # Text / multimodal generation models
    in_rate = (entry.get("input") or {}).get("price")
    out_rate = (entry.get("output") or {}).get("price")
    if in_rate is None or out_rate is None:
        return "N/A"
    if in_tok is None and out_tok is None:
        return "N/A"
    total = ((float(in_tok or 0) / 1_000_000.0) * float(in_rate)) + (
        (float(out_tok or 0) / 1_000_000.0) * float(out_rate)
    )
    return round(total, 8)


def summarize_ai_usage_events(
    rows: Iterable[dict[str, Any]],
    *,
    eval_user_ids: Optional[set[str]] = None,
    cutoff: str = EVAL_COST_CUTOFF,
    prices: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Filter ai_usage_events by cutoff, eval user IDs, and usable units; compute USD where priced."""
    table = prices if prices is not None else load_prices()
    cutoff_dt = _parse_iso(cutoff)

    total_rows = 0
    excluded_before_cutoff = 0
    excluded_non_eval_user = 0
    excluded_failed_outcome = 0
    excluded_null_units = 0
    pre_cutoff_failed = 0
    pre_cutoff_null_units = 0
    pre_cutoff_zero_usd = 0

    included_rows = 0
    computed_costs: list[float] = []
    na_rows = 0

    for row in rows:
        total_rows += 1
        created = _parse_iso(row.get("created_at"))
        in_tok = row.get("input_tokens")
        out_tok = row.get("output_tokens")
        audio_sec = row.get("audio_seconds")
        has_units = any(v is not None for v in (in_tok, out_tok, audio_sec))
        outcome = row.get("outcome")
        db_usd = row.get("usd")

        if cutoff_dt and created and created < cutoff_dt:
            excluded_before_cutoff += 1
            if outcome == "failed":
                pre_cutoff_failed += 1
            if not has_units:
                pre_cutoff_null_units += 1
            if db_usd is None or float(db_usd) <= 0:
                pre_cutoff_zero_usd += 1
            continue

        uid = str(row.get("user_id")) if row.get("user_id") is not None else None
        if eval_user_ids is not None and uid not in eval_user_ids:
            excluded_non_eval_user += 1
            continue

        if outcome == "failed":
            excluded_failed_outcome += 1
            if not has_units:
                excluded_null_units += 1
            continue

        if not has_units:
            excluded_null_units += 1
            continue

        included_rows += 1
        val = compute_row_cost_usd(row, table)
        if val == "N/A":
            na_rows += 1
        else:
            computed_costs.append(float(val))

    return {
        "price_table_version": table.get("price_table_version"),
        "cutoff": cutoff,
        "eval_user_filter": sorted(eval_user_ids) if eval_user_ids is not None else None,
        "total_rows": total_rows,
        "excluded": {
            "before_cutoff": excluded_before_cutoff,
            "before_cutoff_breakdown": {
                "failed_outcome": pre_cutoff_failed,
                "null_units": pre_cutoff_null_units,
                "db_usd_zero_or_null": pre_cutoff_zero_usd,
            },
            "non_eval_user": excluded_non_eval_user,
            "failed_outcome_after_cutoff": excluded_failed_outcome,
            "null_units_after_cutoff": excluded_null_units,
        },
        "included_rows": included_rows,
        "computed_na_rows": na_rows,
        "total_usd": "N/A" if (included_rows == 0 or na_rows > 0) else round(sum(computed_costs), 6),
    }
