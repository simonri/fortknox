"""The mcp-owned connector helpers banking.api.04's Enable Banking client reaches, with their TS behavior while they
are stubs (fake_if_stubbed), so the cases run the real port once mcp lands."""

import re
from typing import Any

import pytest
from api.common.zod import js_trim
from api.mcp import service as connect
from api.tests.ledger.owner_fakes import fake_if_stubbed


def normalize_bank_transaction_code(value: Any) -> str | None:
  """packages/connect-contract/src/index.ts normalizeBankTransactionCode."""
  if isinstance(value, str):
    trimmed = js_trim(value)
    return trimmed or None
  if isinstance(value, dict):

    def text(key: str) -> str | None:
      item = value.get(key)
      if not isinstance(item, str):
        return None
      trimmed = js_trim(item)
      return trimmed or None

    code = text("code")
    if code:
      sub_code = text("sub_code")
      return f"{code}/{sub_code}" if sub_code else code
    return text("description")
  return None


def fake_connect_codes(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, connect, "normalize_bank_transaction_code", normalize_bank_transaction_code)


# packages/connect-contract/src/index.ts connectorErrorSchema and bankSyncResponseSchema (zod) as safeParse results,
# for banking.api.05's connector-mode sync. Issue paths are zod's; the messages follow Zod 4's wording.

_ISO_DATE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")


def _kind(value: Any) -> str:
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "boolean"
  if isinstance(value, int | float):
    return "number"
  if isinstance(value, str):
    return "string"
  if isinstance(value, list):
    return "array"
  return "object"


def _check(
  value: Any, expected: str, path: list[Any], issues: list[dict[str, Any]], *, present: bool = True, nullable: bool = False, optional: bool = False
) -> bool:
  if not present:
    if optional:
      return True
    issues.append({"path": path, "message": f"Invalid input: expected {'number' if expected == 'int' else expected}, received undefined"})
    return False
  if value is None and nullable:
    return True
  kind = _kind(value)
  if kind != ("number" if expected == "int" else expected):
    issues.append({"path": path, "message": f"Invalid input: expected {'number' if expected == 'int' else expected}, received {kind}"})
    return False
  if expected == "int" and (not float(value).is_integer() or value < 0):
    issues.append({"path": path, "message": "Invalid input: expected a non-negative integer"})
    return False
  return True


def safe_parse_connector_error(value: Any) -> dict[str, Any]:
  if not isinstance(value, dict):
    return {"success": False, "issues": [{"path": [], "message": f"Invalid input: expected object, received {_kind(value)}"}]}
  issues: list[dict[str, Any]] = []
  _check(value.get("error"), "string", ["error"], issues, present="error" in value)
  _check(value.get("code"), "string", ["code"], issues, present="code" in value)
  _check(value.get("retryable"), "boolean", ["retryable"], issues, present="retryable" in value, optional=True)
  _check(value.get("detail"), "string", ["detail"], issues, present="detail" in value, nullable=True, optional=True)
  if issues:
    return {"success": False, "issues": issues}
  return {"success": True, "data": {k: value[k] for k in ("error", "code", "retryable", "detail") if k in value}}


_TX_NULLABLE = (
  "counterparty_name",
  "counterparty_account",
  "reference",
  "merchant_category_code",
  "bank_transaction_code",
  "proprietary_bank_transaction_code",
)


def safe_parse_bank_sync_response(value: Any) -> dict[str, Any]:
  if not isinstance(value, dict):
    return {"success": False, "issues": [{"path": [], "message": f"Invalid input: expected object, received {_kind(value)}"}]}
  issues: list[dict[str, Any]] = []
  transactions = value.get("transactions")
  if _check(transactions, "array", ["transactions"], issues, present="transactions" in value):
    for i, tx in enumerate(transactions):
      if not isinstance(tx, dict):
        issues.append({"path": ["transactions", i], "message": f"Invalid input: expected object, received {_kind(tx)}"})
        continue
      at = ["transactions", i]
      if _check(tx.get("booking_date"), "string", [*at, "booking_date"], issues, present="booking_date" in tx) and not _ISO_DATE.match(tx["booking_date"]):
        issues.append({"path": [*at, "booking_date"], "message": "Invalid ISO date"})
      _check(tx.get("amount"), "number", [*at, "amount"], issues, present="amount" in tx)
      for key in ("currency", "description"):
        _check(tx.get(key), "string", [*at, key], issues, present=key in tx)
      for key in _TX_NULLABLE:
        _check(tx.get(key), "string", [*at, key], issues, present=key in tx, nullable=True)
  pages = value.get("raw_pages")
  if _check(pages, "array", ["raw_pages"], issues, present="raw_pages" in value):
    for i, item in enumerate(pages):
      _check(item, "string", ["raw_pages", i], issues)
  _check(value.get("skipped_pending"), "int", ["skipped_pending"], issues, present="skipped_pending" in value)
  for key in ("returned_min_booking_date", "returned_max_booking_date", "effective_date_from"):
    _check(value.get(key), "string", [key], issues, present=key in value, nullable=True)
  _check(value.get("pages"), "int", ["pages"], issues, present="pages" in value)
  if issues:
    return {"success": False, "issues": issues}
  return {"success": True, "data": value}


def fake_connect_contract(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, connect, "safe_parse_connector_error", safe_parse_connector_error)
  fake_if_stubbed(monkeypatch, connect, "safe_parse_bank_sync_response", safe_parse_bank_sync_response)
