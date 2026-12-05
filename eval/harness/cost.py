"""Harness-only AI cost calculation from eval/data/prices.json.

Never modifies application code or ai_usage_events rows.
Computes list-price equivalent costs per dimension, keeps currencies strictly separate
(never adds USD + INR), and returns 'N/A' whenever a needed dimension price is null
or UNVERIFIED.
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
PRICING_BASIS = "list-price equivalent"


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


def _select_entry(model_spec: dict[str, Any], dimension: str) -> Optional[dict[str, Any]]:
    """Return the active list-price entry (applies_to_app=True) for a dimension, or None."""
    entries = model_spec.get("entries") or []
    for item in entries:
        if item.get("dimension") == dimension and item.get("applies_to_app"):
            return item
    # Backward compatibility with legacy dict-shaped v1 schema
    legacy = model_spec.get(dimension)
    return legacy if isinstance(legacy, dict) else None


def _is_verified_priced(entry: Optional[dict[str, Any]]) -> bool:
    if not entry:
        return False
    if entry.get("status") == "UNVERIFIED":
        return False
    return entry.get("price") is not None


def compute_row_cost(row: dict[str, Any], prices: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Compute list-price equivalent cost breakdown for one usage row, keeping currency intact."""
    table = prices if prices is not None else load_prices()
    provider = row.get("provider")
    model = row.get("model")
    task = row.get("task") or row.get("operation")

    na_base = {
        "pricing_basis": PRICING_BASIS,
        "status": "N/A",
        "currency": None,
        "total": "N/A",
        "dimensions": {},
        "reason": None,
    }

    if not provider or not model:
        return {**na_base, "reason": "missing provider or model"}

    model_spec = (table.get("models") or {}).get(f"{provider}/{model}")
    if not model_spec:
        return {**na_base, "reason": f"unknown model {provider}/{model}"}

    in_tok = row.get("input_tokens")
    out_tok = row.get("output_tokens")
    thinking_tok = row.get("thinking_tokens")
    cached_tok = row.get("cached_tokens")
    audio_sec = row.get("audio_seconds")

    dim_costs: dict[str, dict[str, Any]] = {}
    currencies: set[str] = set()

    def _add_token_dim(dim_name: str, token_count: float, entry: Optional[dict[str, Any]]) -> Optional[str]:
        if not _is_verified_priced(entry):
            return f"missing or unverified price for dimension '{dim_name}'"
        cur = entry.get("currency")
        if not cur:
            return f"missing currency for dimension '{dim_name}'"
        currencies.add(cur)
        unit_size = float(entry.get("unit_size") or 1_000_000)
        rate = float(entry["price"])
        cost = round((float(token_count) / unit_size) * rate, 8)
        dim_costs[dim_name] = {
            "units": float(token_count),
            "unit": entry.get("unit"),
            "rate": rate,
            "currency": cur,
            "cost": cost,
        }
        return None

    # 1) Embedding models (input tokens only)
    emb_entry = _select_entry(model_spec, "embedding_input")
    if emb_entry is not None and task in ("embedding", "query_embedding", None):
        if in_tok is None:
            return {**na_base, "reason": "missing input_tokens for embedding row"}
        err = _add_token_dim("embedding_input", float(in_tok), emb_entry)
        if err:
            return {**na_base, "currency": emb_entry.get("currency"), "reason": err}
    # 2) Audio-minute-billed STT models (e.g. sarvam/saaras:v3)
    elif (stt_entry := _select_entry(model_spec, "audio_stt_batch_diarized")) is not None:
        if audio_sec is None:
            return {**na_base, "currency": stt_entry.get("currency"), "reason": "missing audio_seconds for STT row"}
        if not _is_verified_priced(stt_entry):
            return {
                **na_base,
                "currency": stt_entry.get("currency"),
                "reason": f"unverified or null price for {provider}/{model} ({stt_entry.get('status')})",
            }
        cur = stt_entry.get("currency")
        unit_sec = float(stt_entry.get("unit_size_seconds") or 60.0)
        rate = float(stt_entry["price"])
        billed_units = float(audio_sec) / unit_sec
        cost = round(billed_units * rate, 8)
        currencies.add(cur)
        dim_costs["audio_stt_batch_diarized"] = {
            "units": billed_units,
            "audio_seconds": float(audio_sec),
            "unit": stt_entry.get("unit"),
            "rate": rate,
            "currency": cur,
            "cost": cost,
        }
    # 3) Multimodal or text generation models
    else:
        if in_tok is None and out_tok is None and audio_sec is None and thinking_tok is None:
            return {**na_base, "reason": "no usage units present"}

        if in_tok is not None:
            text_in_entry = _select_entry(model_spec, "text_input")
            err = _add_token_dim("text_input", float(in_tok), text_in_entry)
            if err:
                return {**na_base, "reason": err}
        elif audio_sec is not None:
            audio_entry = _select_entry(model_spec, "audio_input")
            if not _is_verified_priced(audio_entry):
                return {**na_base, "reason": "missing or unverified price for audio_input"}
            tok_per_sec = float(audio_entry.get("tokens_per_second") or 32)
            audio_tokens = float(audio_sec) * tok_per_sec
            err = _add_token_dim("audio_input", audio_tokens, audio_entry)
            if err:
                return {**na_base, "reason": err}
            dim_costs["audio_input"]["audio_seconds"] = float(audio_sec)
            dim_costs["audio_input"]["tokens_per_second"] = tok_per_sec

        if cached_tok:
            cached_entry = _select_entry(model_spec, "cached_input")
            if cached_entry is None:
                # Fallback if pricing entry exists with applies_to_app=False
                for it in model_spec.get("entries") or []:
                    if it.get("dimension") == "cached_input":
                        cached_entry = it
                        break
            err = _add_token_dim("cached_input", float(cached_tok), cached_entry)
            if err:
                return {**na_base, "reason": err}

        if out_tok is not None:
            out_entry = _select_entry(model_spec, "output_and_thinking") or _select_entry(model_spec, "output")
            err = _add_token_dim(out_entry["dimension"] if out_entry else "output", float(out_tok), out_entry)
            if err:
                return {**na_base, "reason": err}

        if thinking_tok is not None:
            out_entry = _select_entry(model_spec, "output_and_thinking") or _select_entry(model_spec, "output")
            err = _add_token_dim("thinking_tokens", float(thinking_tok), out_entry)
            if err:
                return {**na_base, "reason": err}

    if not dim_costs:
        return {**na_base, "reason": "no billable dimensions matched"}
    if len(currencies) != 1:
        return {**na_base, "reason": f"mixed or missing currencies in single row: {sorted(currencies)}"}

    currency = next(iter(currencies))
    total = round(sum(d["cost"] for d in dim_costs.values()), 8)
    return {
        "pricing_basis": PRICING_BASIS,
        "status": "OK",
        "currency": currency,
        "total": total,
        "dimensions": dim_costs,
        "reason": None,
    }


def compute_row_cost_usd(row: dict[str, Any], prices: Optional[dict[str, Any]] = None) -> float | str:
    """Backward-compatible wrapper returning USD float or 'N/A'."""
    res = compute_row_cost(row, prices)
    if res["status"] != "OK" or res["currency"] != "USD":
        return "N/A"
    return float(res["total"])


def summarize_ai_usage_events(
    rows: Iterable[dict[str, Any]],
    *,
    eval_user_ids: Optional[set[str]] = None,
    cutoff: str = EVAL_COST_CUTOFF,
    prices: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Filter ai_usage_events and compute list-price equivalent totals separately per currency."""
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
    totals_by_currency: dict[str, float] = {}
    priced_rows_by_currency: dict[str, int] = {}
    na_rows = 0
    na_reasons: dict[str, int] = {}

    for row in rows:
        total_rows += 1
        created = _parse_iso(row.get("created_at"))
        in_tok = row.get("input_tokens")
        out_tok = row.get("output_tokens")
        thinking_tok = row.get("thinking_tokens")
        audio_sec = row.get("audio_seconds")
        has_units = any(v is not None for v in (in_tok, out_tok, thinking_tok, audio_sec))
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
        res = compute_row_cost(row, table)
        if res["status"] != "OK":
            na_rows += 1
            why = res.get("reason") or "N/A"
            na_reasons[why] = na_reasons.get(why, 0) + 1
        else:
            cur = str(res["currency"])
            totals_by_currency[cur] = totals_by_currency.get(cur, 0.0) + float(res["total"])
            priced_rows_by_currency[cur] = priced_rows_by_currency.get(cur, 0) + 1

    rounded_totals = {cur: round(val, 6) for cur, val in sorted(totals_by_currency.items())}
    # Strict single-currency aggregate preserved only when every included row is priced in USD
    usd_only_total: float | str = (
        rounded_totals["USD"]
        if (included_rows > 0 and na_rows == 0 and set(rounded_totals.keys()) == {"USD"})
        else "N/A"
    )

    return {
        "pricing_basis": PRICING_BASIS,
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
        "priced_rows_by_currency": priced_rows_by_currency,
        "totals_by_currency": rounded_totals,
        "computed_na_rows": na_rows,
        "na_reasons": na_reasons,
        "total_usd": usd_only_total,
    }
