"""Fresh Supabase JWT provider for eval scripts (Phase 0, step 5a).

Acquires a fresh access token at startup and refreshes it automatically before
expiry. Credentials are read from environment variables or local .env files
(never hardcoded, never logged or printed).
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx

ROOT = Path(__file__).resolve().parents[2]
ENV_ROOT = (
    Path(os.environ["MEETIQ_SUT_DIR"])
    if os.environ.get("MEETIQ_SUT_DIR")
    else (ROOT if (ROOT / "backend" / ".env").exists() else Path(r"E:\meeting-recorder-bot"))
)


def _load_dotenv_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def decode_jwt_claims_unverified(token: str) -> dict:
    """Decode JWT payload claims without verifying signature (for exp inspection)."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Invalid JWT structure")
    payload = parts[1]
    padded = payload + "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


@dataclass
class _TokenState:
    access_token: str
    refresh_token: Optional[str]
    expires_at: float


class EvalTokenProvider:
    """Thread-safe Supabase JWT provider that mints and refreshes tokens before expiry.

    Resolution order for minting a fresh token:
      1. Password grant if EVAL_USER_EMAIL + EVAL_USER_PASSWORD are set.
      2. Supabase Admin magiclink + verify if SUPABASE_KEY (service_role) and
         EVAL_USER_ID (or EVAL_USER_EMAIL) are available alongside anon key.
    Refresh uses grant_type=refresh_token when a refresh token is held, and
    falls back to re-minting if refresh fails or no refresh token exists.
    """

    def __init__(
        self,
        *,
        supabase_url: Optional[str] = None,
        anon_key: Optional[str] = None,
        service_key: Optional[str] = None,
        user_id: Optional[str] = None,
        email: Optional[str] = None,
        password: Optional[str] = None,
        refresh_leeway_seconds: int = 120,
        timeout_seconds: float = 15.0,
    ) -> None:
        backend_env = _load_dotenv_file(ENV_ROOT / "backend" / ".env")
        frontend_env = _load_dotenv_file(ENV_ROOT / "frontend" / ".env")
        eval_env = _load_dotenv_file(ENV_ROOT / "eval" / ".env.eval")

        self.supabase_url = (
            supabase_url
            or os.environ.get("SUPABASE_URL")
            or backend_env.get("SUPABASE_URL")
            or frontend_env.get("VITE_SUPABASE_URL")
            or ""
        ).rstrip("/")
        self.anon_key = (
            anon_key
            or os.environ.get("SUPABASE_ANON_KEY")
            or os.environ.get("VITE_SUPABASE_ANON_KEY")
            or frontend_env.get("VITE_SUPABASE_ANON_KEY")
            or ""
        )
        self.service_key = (
            service_key
            or os.environ.get("SUPABASE_KEY")
            or backend_env.get("SUPABASE_KEY")
            or ""
        )
        self.user_id = (
            user_id
            or os.environ.get("EVAL_USER_ID")
            or eval_env.get("EVAL_USER_ID")
            or ""
        )
        self.email = (
            email
            or os.environ.get("EVAL_USER_EMAIL")
            or eval_env.get("EVAL_USER_EMAIL")
            or ""
        )
        self.password = (
            password
            or os.environ.get("EVAL_USER_PASSWORD")
            or eval_env.get("EVAL_USER_PASSWORD")
            or ""
        )
        self.refresh_leeway_seconds = refresh_leeway_seconds
        self.timeout_seconds = timeout_seconds

        self._lock = threading.Lock()
        self._state: Optional[_TokenState] = None
        self.mint_count = 0
        self.refresh_count = 0

    def __repr__(self) -> str:
        return (
            f"EvalTokenProvider(supabase_url={self.supabase_url!r}, "
            f"user_id={self.user_id!r}, refresh_leeway_seconds={self.refresh_leeway_seconds})"
        )

    def get_token(self, *, force_refresh: bool = False) -> str:
        """Return a valid access token, minting or refreshing before expiry."""
        with self._lock:
            now = time.time()
            if (
                not force_refresh
                and self._state is not None
                and now < (self._state.expires_at - self.refresh_leeway_seconds)
            ):
                return self._state.access_token

            if self._state is not None and self._state.refresh_token:
                try:
                    self._state = self._refresh(self._state.refresh_token)
                    self.refresh_count += 1
                    return self._state.access_token
                except Exception:
                    # Fall through to a clean mint if the refresh token was revoked/expired.
                    pass

            self._state = self._mint()
            self.mint_count += 1
            return self._state.access_token

    def get_headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.get_token(force_refresh=force_refresh)}"}

    def expires_in_seconds(self) -> Optional[float]:
        with self._lock:
            if self._state is None:
                return None
            return self._state.expires_at - time.time()

    def _build_state(self, payload: dict) -> _TokenState:
        access_token = payload.get("access_token")
        if not access_token:
            raise RuntimeError("Supabase auth response missing access_token")
        claims = decode_jwt_claims_unverified(access_token)
        exp = float(claims.get("exp") or (time.time() + float(payload.get("expires_in", 3600))))
        return _TokenState(
            access_token=access_token,
            refresh_token=payload.get("refresh_token"),
            expires_at=exp,
        )

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        kwargs.setdefault("timeout", self.timeout_seconds)
        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = httpx.request(method, url, **kwargs)
                if resp.status_code in (502, 503, 504) and attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < 2 and not isinstance(exc, httpx.HTTPStatusError):
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise
        raise RuntimeError(f"Auth request failed: {last_exc}")

    def _refresh(self, refresh_token: str) -> _TokenState:
        if not self.supabase_url or not self.anon_key:
            raise RuntimeError("SUPABASE_URL and VITE_SUPABASE_ANON_KEY are required to refresh tokens")
        resp = self._request(
            "POST",
            f"{self.supabase_url}/auth/v1/token",
            params={"grant_type": "refresh_token"},
            headers={"apikey": self.anon_key, "Content-Type": "application/json"},
            json={"refresh_token": refresh_token},
        )
        return self._build_state(resp.json())

    def _resolve_email_from_admin(self) -> str:
        if not self.supabase_url or not self.service_key or not self.user_id:
            raise RuntimeError(
                "Cannot mint token: provide EVAL_USER_EMAIL+EVAL_USER_PASSWORD, or "
                "SUPABASE_URL+SUPABASE_KEY+EVAL_USER_ID+VITE_SUPABASE_ANON_KEY"
            )
        resp = self._request(
            "GET",
            f"{self.supabase_url}/auth/v1/admin/users/{self.user_id}",
            headers={"apikey": self.service_key, "Authorization": f"Bearer {self.service_key}"},
        )
        email = resp.json().get("email")
        if not email:
            raise RuntimeError("Target eval user has no email in Supabase Auth")
        return email

    def _mint(self) -> _TokenState:
        if not self.supabase_url or not self.anon_key:
            raise RuntimeError("SUPABASE_URL and VITE_SUPABASE_ANON_KEY are required to mint tokens")

        if self.email and self.password:
            resp = self._request(
                "POST",
                f"{self.supabase_url}/auth/v1/token",
                params={"grant_type": "password"},
                headers={"apikey": self.anon_key, "Content-Type": "application/json"},
                json={"email": self.email, "password": self.password},
            )
            return self._build_state(resp.json())

        email = self.email or self._resolve_email_from_admin()
        if not self.service_key:
            raise RuntimeError("SUPABASE_KEY (service_role) is required for admin magiclink minting")

        link_resp = self._request(
            "POST",
            f"{self.supabase_url}/auth/v1/admin/generate_link",
            headers={
                "apikey": self.service_key,
                "Authorization": f"Bearer {self.service_key}",
                "Content-Type": "application/json",
            },
            json={"type": "magiclink", "email": email},
        )
        link_json = link_resp.json()
        props = link_json.get("properties") or link_json
        hashed_token = props.get("hashed_token")
        if not hashed_token:
            raise RuntimeError("Supabase generate_link did not return hashed_token")

        verify_resp = self._request(
            "POST",
            f"{self.supabase_url}/auth/v1/verify",
            headers={"apikey": self.anon_key, "Content-Type": "application/json"},
            json={"type": "magiclink", "token_hash": hashed_token},
        )
        return self._build_state(verify_resp.json())
