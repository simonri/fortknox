"""What the capital services share when they read an input, write a row and answer."""

from datetime import date
from typing import Any
from uuid import UUID

from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.js_json import js_number
from api.money import Number, to_double


def uuid_or_none(value: str | None) -> UUID | None:
  return UUID(value) if value else None


def date_or_none(value: str | None) -> date | None:
  return date.fromisoformat(value) if value else None


def warning(code: str, sv: str, en: str) -> dict[str, str]:
  return {"code": code, "message_sv": sv, "message_en": en}


def refused(code: str, message_sv: str | None = None, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, message_sv=message_sv, details=details)


def kr(amount: Number | None) -> str:
  """An amount as the TS templates printed it."""
  return "null" if amount is None else js_number(to_double(amount))
