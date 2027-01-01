"""What the intents' captures and prompts share: JavaScript's number text, and a tolerant read of an extraction."""

from collections.abc import Mapping
from typing import Any

from api.common.format import intl_decimal


def sv(amount: Any) -> str:
  """`amount.toLocaleString('sv-SE')`."""
  return amount if isinstance(amount, str) else intl_decimal(amount)


def section(extraction: Mapping[str, Any] | None, key: str) -> Mapping[str, Any]:
  """One object of an AI extraction, empty when it is missing."""
  value = (extraction or {}).get(key)
  return value if isinstance(value, Mapping) else {}


def known(value: Any, absent: str = "?") -> Any:
  """`value ?? absent`."""
  return absent if value is None else value


def opening(profile_summary: str | None) -> list[str]:
  return [f"Företagets profil: {profile_summary}", ""] if profile_summary else []
