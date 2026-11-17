"""The mcp-owned connector helpers banking.api.04's Enable Banking client reaches, with their TS behavior while they
are stubs (fake_if_stubbed), so the cases run the real port once mcp lands."""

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
