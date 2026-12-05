"""Self-checks for eval/harness/cost.py and eval/data/prices.json."""
from __future__ import annotations

import pytest

from eval.harness.cost import (
    PRICING_BASIS,
    compute_row_cost,
    compute_row_cost_usd,
    load_prices,
    summarize_ai_usage_events,
)


def test_one_million_tokens_returns_exact_list_price():
    prices = load_prices()
    res = compute_row_cost(
        {
            "provider": "gemini",
            "model": "gemini-3.6-flash",
            "operation": "chat",
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
        },
        prices,
    )
    assert res["pricing_basis"] == PRICING_BASIS
    assert res["status"] == "OK"
    assert res["currency"] == "USD"
    assert res["dimensions"]["text_input"]["cost"] == pytest.approx(0.75)
    assert res["dimensions"]["output_and_thinking"]["cost"] == pytest.approx(3.75)
    assert res["total"] == pytest.approx(4.50)


def test_embedding_and_groq_and_sarvam_llm_exact_prices():
    prices = load_prices()

    gem_emb = compute_row_cost(
        {"provider": "gemini", "model": "gemini-embedding-001", "operation": "embedding", "input_tokens": 1_000_000},
        prices,
    )
    assert gem_emb["currency"] == "USD"
    assert gem_emb["total"] == pytest.approx(0.15)

    jina_emb = compute_row_cost(
        {"provider": "jina", "model": "jina-embeddings-v3", "operation": "embedding", "input_tokens": 1_000_000},
        prices,
    )
    assert jina_emb["currency"] == "USD"
    assert jina_emb["total"] == pytest.approx(0.05)

    groq_chat = compute_row_cost(
        {"provider": "groq", "model": "openai/gpt-oss-120b", "operation": "chat", "input_tokens": 1_000_000, "output_tokens": 1_000_000},
        prices,
    )
    assert groq_chat["currency"] == "USD"
    assert groq_chat["total"] == pytest.approx(1.04)

    sarvam_llm = compute_row_cost(
        {"provider": "sarvam", "model": "sarvam-105b", "operation": "summary", "input_tokens": 1_000_000, "output_tokens": 1_000_000},
        prices,
    )
    assert sarvam_llm["currency"] == "INR"
    assert sarvam_llm["total"] == pytest.approx(35.0)
    assert compute_row_cost_usd(
        {"provider": "sarvam", "model": "sarvam-105b", "operation": "summary", "input_tokens": 1_000_000, "output_tokens": 1_000_000},
        prices,
    ) == "N/A"


def test_audio_seconds_conversion_for_gemini_and_synthetic_sarvam():
    prices = load_prices()

    # Gemini audio: 1000s * 32 tok/s = 32,000 tokens -> 0.032 * $0.75 = $0.024
    gem_audio = compute_row_cost(
        {"provider": "gemini", "model": "gemini-3.6-flash", "operation": "transcription", "audio_seconds": 1000},
        prices,
    )
    assert gem_audio["status"] == "OK"
    assert gem_audio["currency"] == "USD"
    assert gem_audio["dimensions"]["audio_input"]["units"] == 32_000
    assert gem_audio["total"] == pytest.approx(0.024)

    # Real repo prices.json keeps sarvam/saaras:v3 UNVERIFIED (null -> N/A)
    sarvam_unverified = compute_row_cost(
        {"provider": "sarvam", "model": "saaras:v3", "operation": "transcription", "audio_seconds": 120},
        prices,
    )
    assert sarvam_unverified["status"] == "N/A"
    assert sarvam_unverified["total"] == "N/A"

    # Synthetic verification with hypothetical INR/min rate: 90s = 1.5 min @ INR 0.59/min = INR 0.885
    synthetic_prices = {
        "price_table_version": "synthetic",
        "models": {
            "sarvam/saaras:v3": {
                "entries": [
                    {
                        "dimension": "audio_stt_batch_diarized",
                        "unit": "INR per audio minute",
                        "unit_size_seconds": 60,
                        "price": 0.59,
                        "currency": "INR",
                        "applies_to_app": True,
                        "status": "VERIFIED",
                    }
                ]
            }
        },
    }
    sarvam_syn = compute_row_cost(
        {"provider": "sarvam", "model": "saaras:v3", "operation": "transcription", "audio_seconds": 90},
        synthetic_prices,
    )
    assert sarvam_syn["status"] == "OK"
    assert sarvam_syn["currency"] == "INR"
    assert sarvam_syn["total"] == pytest.approx(0.885)


def test_mixed_currencies_reported_separately_and_never_summed():
    prices = load_prices()
    rows = [
        {
            "created_at": "2026-12-06T00:00:00+00:00",
            "outcome": "ok",
            "provider": "gemini",
            "model": "gemini-3.6-flash",
            "operation": "chat",
            "input_tokens": 1_000_000,
            "output_tokens": 0,
        },
        {
            "created_at": "2026-12-06T00:01:00+00:00",
            "outcome": "ok",
            "provider": "sarvam",
            "model": "sarvam-105b",
            "operation": "summary",
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
        },
        {
            "created_at": "2026-12-06T00:02:00+00:00",
            "outcome": "fallback",
            "provider": "sarvam",
            "model": "saaras:v3",
            "operation": "transcription",
            "audio_seconds": 60,
        },
    ]
    summary = summarize_ai_usage_events(rows, prices=prices)
    assert summary["pricing_basis"] == PRICING_BASIS
    assert summary["included_rows"] == 3
    assert summary["totals_by_currency"] == {"INR": 35.0, "USD": 0.75}
    assert summary["priced_rows_by_currency"] == {"INR": 1, "USD": 1}
    assert summary["computed_na_rows"] == 1
    assert summary["total_usd"] == "N/A"
