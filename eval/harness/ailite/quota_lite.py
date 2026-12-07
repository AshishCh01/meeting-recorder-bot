"""Quota & pacing manager for Phases 5-9 LITE-AUTO (hard cap = 150 AI calls).

- Never prints or logs secret key values (only 8-char SHA-256 fingerprints).
- Paces every provider <= 1 req/s (slower where documented limits require: Groq >= 2.2s, Sarvam >= 3.2s).
- Enforces the strict 429/quota rule: max 2 attempts with <= 30s backoff; on persistent
  429 / quota error, marks that provider exhausted so remaining items become N/A immediately.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

import psycopg

from eval.harness.safety import ENV_ROOT, load_dotenv_dict

T = TypeVar("T")

HARD_CALL_CAP = 150
MIN_INTERVALS_S = {
    "gemini": 1.2,
    "sarvam": 3.2,   # documented 20 RPM on Pay-as-you-go batch STT
    "jina": 1.0,     # documented 100 RPM free tier
    "groq": 2.3,     # documented 30 RPM, 8,000 TPM free tier
}

QUOTA_PATTERNS = (
    "429",
    "resource_exhausted",
    "quota",
    "rate limit",
    "rate_limit",
    "too many requests",
    "insufficient_quota",
    "tokens per minute",
    "requests per day",
)


def is_quota_error(exc_or_msg: Any) -> bool:
    txt = str(exc_or_msg).lower()
    return any(tok in txt for tok in QUOTA_PATTERNS)


def parse_reset_seconds(header_val: str | None) -> float:
    if not header_val:
        return 0.0
    s = header_val.strip().lower()
    total = 0.0
    for num, unit in re.findall(r"([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m|h)", s):
        val = float(num)
        if unit == "ms":
            total += val / 1000.0
        elif unit == "s":
            total += val
        elif unit == "m":
            total += val * 60.0
        elif unit == "h":
            total += val * 3600.0
    if total == 0.0:
        try:
            total = float(s)
        except ValueError:
            total = 0.0
    return total


def resolve_provider_keys() -> tuple[dict[str, str], dict[str, Any]]:
    """Prefer newly rotated keys in eval/.env.eval over backend/.env without printing secrets."""
    be = load_dotenv_dict(ENV_ROOT / "backend" / ".env")
    ev = load_dotenv_dict(ENV_ROOT / "eval" / ".env.eval")
    keys: dict[str, str] = {}
    fingerprints: dict[str, Any] = {}
    for env_var in ("GEMINI_API_KEY", "SARVAM_API_KEY", "JINA_API_KEY", "GROQ_API_KEY"):
        ev_v = (ev.get(env_var) or "").strip()
        be_v = (be.get(env_var) or "").strip()
        val = ev_v or be_v
        source = "eval/.env.eval" if ev_v else ("backend/.env" if be_v else None)
        keys[env_var] = val
        fingerprints[env_var] = {
            "present": bool(val),
            "source": source,
            "sha256_8": hashlib.sha256(val.encode("utf-8")).hexdigest()[:8] if val else None,
        }
    return keys, fingerprints


class QuotaLiteManager:
    """Thread-safe budget + pacer combining direct harness calls and ai_usage_events deltas."""

    def __init__(
        self,
        *,
        state_path: Path,
        dsn: str,
        baseline_max_event_id: int,
        hard_cap: int = HARD_CALL_CAP,
    ) -> None:
        self.state_path = state_path
        self.dsn = dsn
        self.baseline_max_event_id = int(baseline_max_event_id)
        self.hard_cap = int(hard_cap)
        self._lock = threading.Lock()
        self._last_call_ts: dict[str, float] = {}
        self._next_allowed_ts: dict[str, float] = {}

        if state_path.exists():
            self.state = json.loads(state_path.read_text(encoding="utf-8"))
        else:
            self.state = {
                "hard_cap": self.hard_cap,
                "baseline_max_event_id": self.baseline_max_event_id,
                "direct_calls_by_provider": {"gemini": 0, "sarvam": 0, "jina": 0, "groq": 0},
                "provider_exhausted": {},
                "call_log": [],
            }
            self._persist()

    def _persist(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")

    def db_usage_delta(self) -> dict[str, Any]:
        with psycopg.connect(self.dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT provider, COUNT(*) FROM public.ai_usage_events WHERE id > %s GROUP BY provider",
                (self.baseline_max_event_id,),
            )
            by_prov = {str(r[0]): int(r[1]) for r in cur.fetchall()}
        return {"total": sum(by_prov.values()), "by_provider": by_prov}

    def total_calls_used(self) -> tuple[int, dict[str, Any]]:
        direct_tot = sum(int(v) for v in self.state["direct_calls_by_provider"].values())
        db_info = self.db_usage_delta()
        return direct_tot + db_info["total"], {
            "direct_harness_calls": direct_tot,
            "direct_by_provider": dict(self.state["direct_calls_by_provider"]),
            "db_events_delta": db_info["total"],
            "db_by_provider": db_info["by_provider"],
        }

    def check_budget(self, provider: str, needed: int = 1) -> tuple[bool, str | None]:
        with self._lock:
            ex = self.state["provider_exhausted"].get(provider)
        if ex:
            return False, f"quota exhausted ({ex.get('reason', 'previous 429')})"
        total, _ = self.total_calls_used()
        if total + needed > self.hard_cap:
            return False, f"AI call cap ({self.hard_cap}) reached ({total} used)"
        return True, None

    def mark_exhausted(self, provider: str, reason: str) -> None:
        with self._lock:
            self.state["provider_exhausted"][provider] = {
                "reason": reason[:300],
                "marked_at": time.time(),
            }
            self._persist()

    def record_direct_call(self, provider: str, label: str, status: str, latency_ms: float | None = None, note: str = "") -> None:
        with self._lock:
            d = self.state["direct_calls_by_provider"]
            d[provider] = int(d.get(provider, 0)) + 1
            self.state["call_log"].append({
                "provider": provider,
                "label": label,
                "status": status,
                "latency_ms": latency_ms,
                "note": note[:240],
            })
            self._persist()

    def wait_slot(self, provider: str) -> None:
        min_gap = MIN_INTERVALS_S.get(provider, 1.0)
        with self._lock:
            now = time.monotonic()
            t_last = self._last_call_ts.get(provider, 0.0)
            t_next = self._next_allowed_ts.get(provider, 0.0)
            target = max(t_last + min_gap, t_next, now)
            sleep_s = max(0.0, target - now)
            self._last_call_ts[provider] = target
        if sleep_s > 0:
            time.sleep(min(30.0, sleep_s))

    def note_headers(self, provider: str, headers: dict[str, str], est_next_tokens: int = 2200) -> None:
        if provider != "groq":
            return
        lower = {k.lower(): v for k, v in headers.items()}
        rem_tok = lower.get("x-ratelimit-remaining-tokens")
        rst_tok = lower.get("x-ratelimit-reset-tokens")
        rem_req = lower.get("x-ratelimit-remaining-requests")
        if rem_req is not None and int(float(rem_req)) <= 0:
            self.mark_exhausted("groq", "x-ratelimit-remaining-requests == 0")
            return
        if rem_tok is not None:
            try:
                rem = int(float(rem_tok))
                if rem < est_next_tokens:
                    wait_s = min(30.0, max(2.0, parse_reset_seconds(rst_tok) + 0.5))
                    with self._lock:
                        self._next_allowed_ts["groq"] = time.monotonic() + wait_s
            except ValueError:
                pass

    def call_with_guard(self, provider: str, label: str, fn: Callable[[], T]) -> tuple[bool, T | None, str | None]:
        """Run up to 2 attempts with <= 30s backoff on quota/429 errors; marks exhausted if still failing."""
        ok, why = self.check_budget(provider, needed=1)
        if not ok:
            return False, None, why

        last_err = ""
        for attempt in (1, 2):
            self.wait_slot(provider)
            t0 = time.perf_counter()
            try:
                res = fn()
                dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self.record_direct_call(provider, label, "ok", latency_ms=dt_ms)
                return True, res, None
            except Exception as exc:
                dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                last_err = f"{type(exc).__name__}: {exc}"
                if is_quota_error(exc):
                    self.record_direct_call(provider, label, f"quota_err_att{attempt}", latency_ms=dt_ms, note=last_err)
                    if attempt == 1:
                        time.sleep(15.0)
                        continue
                    self.mark_exhausted(provider, last_err)
                    return False, None, f"quota exhausted ({last_err})"
                self.record_direct_call(provider, label, f"err_att{attempt}", latency_ms=dt_ms, note=last_err)
                return False, None, last_err

        self.mark_exhausted(provider, last_err)
        return False, None, f"quota exhausted ({last_err})"
