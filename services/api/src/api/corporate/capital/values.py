"""What the capital services share when they read an input and write a row."""

from datetime import date
from uuid import UUID


def uuid_or_none(value: str | None) -> UUID | None:
  return UUID(value) if value else None


def date_or_none(value: str | None) -> date | None:
  return date.fromisoformat(value) if value else None


def warning(code: str, sv: str, en: str) -> dict[str, str]:
  return {"code": code, "message_sv": sv, "message_en": en}
