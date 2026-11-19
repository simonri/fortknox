"""Port of src/lib/cash-accounts/__tests__/primary.test.ts (6 cases, 10 rows): primaryIneligibleReason and makePrimary
(api.cash_accounts.primary, ported early by banking.api.01).

The TS mocked the make_cash_account_primary RPC with queued results. Here the RPC port is replaced for the refusal and
error cases; "accepts the row as a one-element array" (a PostgREST shape) becomes the real RPC answering the row on real
rows. That it agrees with the UI-side mirror is asserted against real Postgres by the routing-audit pg suite."""

from typing import Any
from uuid import UUID

import pytest
from api.cash_accounts import primary
from api.cash_accounts.primary import CashAccountPrimaryError, MakePrimaryResult, make_primary, primary_ineligible_reason
from api.tests.banking.conftest import insert_cash_account
from sqlalchemy.ext.asyncio import AsyncSession

ROW = {
  "id": "ca-1940",
  "company_id": "c1",
  "ledger_account": "1940",
  "currency": "SEK",
  "enabled": True,
  "is_primary": True,
  "bank_connection_id": None,
}


class TestPrimaryIneligibleReason:
  def test_accepts_an_enabled_sek_giro_or_bank_account(self) -> None:
    assert primary_ineligible_reason({"enabled": True, "currency": "SEK", "ledger_account": "1940"}) is None
    assert primary_ineligible_reason({"enabled": True, "currency": "sek", "ledger_account": "1920"}) is None

  def test_refuses_in_a_fixed_order_disabled_then_currency_then_ledger(self) -> None:
    assert primary_ineligible_reason({"enabled": False, "currency": "EUR", "ledger_account": "1686"}) == "disabled"
    assert primary_ineligible_reason({"enabled": True, "currency": "EUR", "ledger_account": "1686"}) == "not_sek"
    assert primary_ineligible_reason({"enabled": True, "currency": "SEK", "ledger_account": "1686"}) == "not_bank_account"
    assert primary_ineligible_reason({"enabled": True, "currency": "SEK", "ledger_account": "1910"}) == "not_bank_account"


class Rpc:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, data: Any = None, error: Exception | None = None) -> None:
    self.calls: list[tuple[Any, Any]] = []

    async def rpc(_session: Any, company_id: Any, cash_account_id: Any) -> Any:
      self.calls.append((company_id, cash_account_id))
      if error is not None:
        raise error
      return data

    monkeypatch.setattr(primary, "make_cash_account_primary", rpc)


@pytest.mark.asyncio
class TestMakePrimary:
  async def test_is_one_rpc_call_check_and_swap_together(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpc(monkeypatch, ROW)
    assert await make_primary(session, "c1", "ca-1940") == MakePrimaryResult(ok=True, account=ROW)
    assert rpc.calls == [("c1", "ca-1940")]

  async def test_answers_the_row_the_rpc_returns(self, session: AsyncSession, company: UUID) -> None:
    cash_id = await insert_cash_account(session, company, ledger_account="1940")
    result = await make_primary(session, company, cash_id)
    assert result.ok is True
    assert result.account is not None
    assert (result.account["id"], result.account["is_primary"]) == (cash_id, True)

  @pytest.mark.parametrize(
    ("message", "reason"),
    [
      ("CASH_ACCOUNT_NOT_FOUND", "not_found"),
      ("CASH_ACCOUNT_PRIMARY_ADMIN_ONLY: only owner or admin may choose the primary bank account", "forbidden"),
      ("CASH_ACCOUNT_PRIMARY_INELIGIBLE: disabled", "disabled"),
      ("CASH_ACCOUNT_PRIMARY_INELIGIBLE: not_sek", "not_sek"),
      ("CASH_ACCOUNT_PRIMARY_INELIGIBLE: not_bank_account", "not_bank_account"),
    ],
  )
  async def test_turns_the_refusal_into_a_reason(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, reason: str) -> None:
    Rpc(monkeypatch, error=CashAccountPrimaryError(message, "P0001"))
    assert await make_primary(session, "c1", "ca-1940") == MakePrimaryResult(ok=False, reason=reason)  # type: ignore[arg-type]

  async def test_throws_on_any_other_rpc_error_instead_of_inventing_a_reason(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpc(monkeypatch, error=CashAccountPrimaryError("connection reset", "08006"))
    with pytest.raises(Exception, match="makePrimary failed: connection reset"):
      await make_primary(session, "c1", "ca-1940")
