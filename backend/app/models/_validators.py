"""Shared Pydantic validation helpers for user-supplied request payloads."""
from typing import Any

from pydantic import BaseModel, model_validator


def _contains_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_contains_nul(k) or _contains_nul(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_nul(item) for item in value)
    return False


class NoNulBaseModel(BaseModel):
    """Rejects ASCII NUL (\\x00) characters in any text field with HTTP 422."""

    @model_validator(mode="before")
    @classmethod
    def _reject_nul_bytes(cls, data: Any) -> Any:
        if _contains_nul(data):
            raise ValueError("Input must not contain NUL (\\x00) characters")
        return data
