"""Accounted's src/lib/__tests__/resolve-account.test.ts (same scenarios, same expected values). The subject,
lib/cash-accounts/resolve-account.ts, is banking's (wave 2): every case waits on its stub."""

from typing import Any

import pytest

pytestmark = pytest.mark.needs_stub("api.cash_accounts.service.resolve_account")


def make_cash_account(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "ca-1",
    "company_id": "company-1",
    "bank_connection_id": None,
    "external_uid": None,
    "iban": None,
    "bban": None,
    "payee_iban": None,
    "bank_name": None,
    "clearing_number": None,
    "account_number": None,
    "bankgiro": None,
    "plusgiro": None,
    "swish": None,
    "bic": None,
    "bank_code": None,
    "foreign_account_number": None,
    "invoice_payee": False,
    "name": None,
    "currency": "SEK",
    "ledger_account": "1930",
    "balance": None,
    "available_balance": None,
    "balance_updated_at": None,
    "enabled": True,
    "is_primary": True,
    "source": "manual",
    "voucher_series": None,
    "created_at": "2024-01-01T00:00:00Z",
    "updated_at": "2024-01-01T00:00:00Z",
    **overrides,
  }


def resolve(accounts: list[dict[str, Any]], cash_account_id: str | None, currency: str) -> dict[str, Any]:
  from api.cash_accounts.service import resolve_account

  return resolve_account(accounts, cash_account_id, currency)


class TestResolveAccount:
  def test_returns_the_ledger_account_for_the_bound_cash_account_when_cash_account_id_matches(self) -> None:
    accounts = [make_cash_account(id="ca-1", ledger_account="1930"), make_cash_account(id="ca-2", ledger_account="1940", is_primary=False)]
    assert resolve(accounts, "ca-2", "SEK") == {"account": "1940", "fallback": False}

  def test_falls_back_to_the_sole_enabled_same_currency_account_when_cash_account_id_is_null(self) -> None:
    accounts = [make_cash_account(id="ca-1", ledger_account="1920", currency="EUR")]
    assert resolve(accounts, None, "EUR") == {"account": "1920", "fallback": False}

  def test_falls_back_to_1930_when_cash_account_id_is_null_and_multiple_same_currency_accounts_exist(self) -> None:
    accounts = [
      make_cash_account(id="ca-1", ledger_account="1930", currency="SEK"),
      make_cash_account(id="ca-2", ledger_account="1940", currency="SEK", is_primary=False),
    ]
    assert resolve(accounts, None, "SEK") == {"account": "1930", "fallback": True}

  def test_falls_back_to_1930_when_cash_account_id_does_not_match_any_account(self) -> None:
    assert resolve([make_cash_account(id="ca-1", ledger_account="1930")], "ca-unknown", "SEK") == {"account": "1930", "fallback": True}

  def test_falls_back_to_1930_when_accounts_list_is_empty(self) -> None:
    assert resolve([], None, "SEK") == {"account": "1930", "fallback": True}

  def test_ignores_disabled_accounts_in_the_currency_fallback_path(self) -> None:
    accounts = [
      make_cash_account(id="ca-1", ledger_account="1930", enabled=True),
      make_cash_account(id="ca-2", ledger_account="1940", enabled=False, is_primary=False),
    ]
    assert resolve(accounts, None, "SEK") == {"account": "1930", "fallback": False}
