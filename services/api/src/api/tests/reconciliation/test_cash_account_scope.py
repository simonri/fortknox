"""src/lib/reconciliation/__tests__/cash-account-scope.test.ts against api.reconciliation.cash_account_scope.

The TS queued each cash_accounts lookup's answer and recorded the eq() filters; here the rows are real and a spy on
db.one records each lookup (its statement and parameters), which pins the tenant + account scoping and the number of
lookups. The two states the schema forbids (null currency / is_primary, both NOT NULL; a result without a data key,
which in Python is the same None as no row) are checked on to_scope directly."""

from typing import Any

import pytest
from api.reconciliation import cash_account_scope as scope_module
from api.reconciliation import db
from api.reconciliation.cash_account_scope import CashAccountScope, resolve_cash_account_scope, to_scope
from api.tests.fixtures.pg import Seeded, insert_company, insert_user
from api.tests.reconciliation.rows import cash_account, raise_db_error
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Lookups:
  """A spy on db.one: each cash_accounts lookup's parameters, in order; `fail_on` makes that call (0-based) a real
  database error."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, fail_on: int | None = None) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    real = db.one

    async def one(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
      self.calls.append((sql, dict(params or {})))
      if fail_on is not None and len(self.calls) - 1 == fail_on:
        await raise_db_error(session, "canceling statement")
      return await real(session, sql, params)

    monkeypatch.setattr(scope_module.db, "one", one)

  @property
  def tables(self) -> list[str]:
    return ["cash_accounts" for sql, _ in self.calls if "FROM cash_accounts" in sql]


async def other_company_1930(session: AsyncSession) -> None:
  """Another tenant's primary 1930 row: never the answer."""
  owner = await insert_user(session)
  await cash_account(session, await insert_company(session, owner), "1930", is_primary=True)


class TestResolveCashAccountScope:
  async def test_resolves_the_primary_1930_row_and_claims_unassigned_rows(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await other_company_1930(session)
    cash_1930 = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    lookups = Lookups(monkeypatch)

    scope = await resolve_cash_account_scope(session, tenant.company_id)

    assert scope == CashAccountScope(account_number="1930", currency="SEK", cash_account_id=str(cash_1930), include_unassigned=True, found=True)
    # One lookup only: the primary fallback must not fire when 1930 resolved.
    assert lookups.tables == ["cash_accounts"]
    # '1930' reaches the filter as a string, alongside the tenant scope.
    assert lookups.calls[0][1] == {"c": str(tenant.company_id), "acct": "1930"}
    assert "SELECT id, currency, is_primary, ledger_account FROM cash_accounts" in lookups.calls[0][0]

  async def test_never_claims_unassigned_rows_for_a_non_primary_account(self, session: AsyncSession, tenant: Seeded) -> None:
    # A savings account pulling in the checking account's NULL cash_account_id rows is the double-count
    # include_unassigned exists to prevent.
    savings = await cash_account(session, tenant.company_id, "1931", is_primary=False)

    scope = await resolve_cash_account_scope(session, tenant.company_id, "1931")

    assert scope.include_unassigned is False
    assert scope.cash_account_id == str(savings)
    assert scope.account_number == "1931"
    assert scope.found is True

  async def test_carries_the_account_currency_so_eur_gl_movements_are_not_compared_with_sek_rows(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    eur = await cash_account(session, tenant.company_id, "1932", currency="EUR")
    lookups = Lookups(monkeypatch)

    scope = await resolve_cash_account_scope(session, tenant.company_id, "1932")

    assert scope.currency == "EUR"
    assert scope.cash_account_id == str(eur)
    assert lookups.calls[0][1]["acct"] == "1932"

  async def test_falls_back_to_the_primary_cash_account_when_the_company_has_no_1930_row(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The worst instance of #1290: two SEK cash accounts, no 1930 row, nothing booked on 1930.
    primary = await cash_account(session, tenant.company_id, "1935", is_primary=True)
    await cash_account(session, tenant.company_id, "1936")
    lookups = Lookups(monkeypatch)

    scope = await resolve_cash_account_scope(session, tenant.company_id)

    assert scope == CashAccountScope(account_number="1935", currency="SEK", cash_account_id=str(primary), include_unassigned=True, found=True)
    assert [params for _, params in lookups.calls] == [{"c": str(tenant.company_id), "acct": "1930"}, {"c": str(tenant.company_id)}]
    assert "is_primary = true" in lookups.calls[1][0]

  async def test_does_not_fall_back_to_the_primary_account_when_the_caller_named_an_account(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # gnubok_get_reconciliation_status must be able to reject "1931" as unknown.
    await cash_account(session, tenant.company_id, "1935", is_primary=True)
    lookups = Lookups(monkeypatch)

    scope = await resolve_cash_account_scope(session, tenant.company_id, "1931")

    assert scope.found is False
    assert scope.account_number == "1931"
    assert scope.cash_account_id is None
    assert lookups.tables == ["cash_accounts"]

  async def test_falls_back_to_the_legacy_currency_only_scope_when_the_company_has_no_cash_accounts_at_all(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    await other_company_1930(session)

    scope = await resolve_cash_account_scope(session, tenant.company_id)

    assert scope == CashAccountScope(account_number="1930", currency="SEK", cash_account_id=None, include_unassigned=True, found=False)

  async def test_tolerates_null_currency_and_is_primary_without_widening_the_scope(self) -> None:
    # Not a reachable DB state (both columns NOT NULL): an absent is_primary means "do NOT claim the unassigned rows".
    scope = to_scope({"id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc", "currency": None, "is_primary": None, "ledger_account": "1930"}, "1930")

    assert scope.currency == "SEK"
    assert scope.include_unassigned is False
    assert scope.found is True

  async def test_reports_found_false_when_the_lookup_answers_no_row(self, session: AsyncSession, tenant: Seeded) -> None:
    # `found` is the shared "no cash_accounts row" contract callers reject an unknown account number on.
    assert to_scope(None, "9999").found is False
    scope = await resolve_cash_account_scope(session, tenant.company_id, "9999")
    assert scope.found is False
    assert scope.cash_account_id is None

  async def test_fails_closed_on_a_lookup_error_instead_of_returning_the_unscoped_fallback(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    Lookups(monkeypatch, fail_on=0)

    with pytest.raises(RuntimeError, match="^Kunde inte hämta kassakonto 1931$"):
      await resolve_cash_account_scope(session, tenant.company_id, "1931")

  async def test_fails_closed_when_the_primary_account_fallback_lookup_errors(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    Lookups(monkeypatch, fail_on=1)

    with pytest.raises(RuntimeError, match="^Kunde inte hämta företagets primära kassakonto$"):
      await resolve_cash_account_scope(session, tenant.company_id)
