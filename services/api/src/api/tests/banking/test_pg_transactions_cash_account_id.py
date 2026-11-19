"""Port of tests/pg/transactions-cash-account-id.pg.test.ts (2), the current-schema coverage of
transactions.cash_account_id: the FK's ON DELETE SET NULL keeps the transaction when its cash account goes, and the
account-scoped predicate (scopeTransactionsToAccount, api.reconciliation.bank_reconciliation.scope_transactions_to_account) lets only the primary account claim
NULL rows of its currency. The predicate is mirrored in SQL as the TS mirrored it.

The historical backfills of transactions-cash-account-backfill.pg.test.ts are not ported (DECISIONS banking.tests.03).
"""

import pytest
from api.tests.banking.pg_world import insert_cash_account, insert_transaction, rows
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestSchemaAndFk:
  async def test_on_delete_set_null_keeps_the_transaction_when_its_cash_account_is_deleted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    ca_id = await insert_cash_account(session, s.company_id, "1930")
    tx_id = await insert_transaction(session, s.company_id, s.user_id, cash_account_id=ca_id)

    await session.execute(text("DELETE FROM cash_accounts WHERE id = :id"), {"id": ca_id})

    found = await rows(session, "SELECT id, cash_account_id FROM transactions WHERE id = :id", id=tx_id)
    assert len(found) == 1  # the transaction survived
    assert found[0]["cash_account_id"] is None  # the link was nulled, not cascaded


class TestAccountScopedQueryIsolation:
  async def test_only_the_primary_account_claims_null_rows_a_secondary_same_currency_account_stays_strict(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    ca1930 = await insert_cash_account(session, s.company_id, "1930", currency="SEK")
    ca1931 = await insert_cash_account(session, s.company_id, "1931", currency="SEK")

    tx1930 = await insert_transaction(session, s.company_id, s.user_id, currency="SEK", cash_account_id=ca1930)
    tx1931 = await insert_transaction(session, s.company_id, s.user_id, currency="SEK", cash_account_id=ca1931)
    tx_null_sek = await insert_transaction(session, s.company_id, s.user_id, currency="SEK")
    tx_null_eur = await insert_transaction(session, s.company_id, s.user_id, currency="EUR")

    # The runtime predicate of scopeTransactionsToAccount(); include_unassigned is the account's is_primary:
    #   primary:    cash_account_id = X OR (cash_account_id IS NULL AND currency = cur)
    #   secondary:  cash_account_id = X AND currency = cur
    async def scoped(cash_account_id: str, currency: str, include_unassigned: bool) -> list[str]:
      predicate = (
        "(cash_account_id = :ca OR (cash_account_id IS NULL AND currency = :cur))" if include_unassigned else "(cash_account_id = :ca AND currency = :cur)"
      )
      found = await rows(
        session, f"SELECT id::text AS id FROM transactions WHERE company_id = :c AND {predicate}", c=s.company_id, ca=cash_account_id, cur=currency
      )
      return [r["id"] for r in found]

    # The primary (1930) claims the legacy NULL SEK row through the fallback.
    for1930 = await scoped(ca1930, "SEK", True)
    assert tx1930 in for1930
    assert tx_null_sek in for1930
    assert tx1931 not in for1930  # the other account never leaks
    assert tx_null_eur not in for1930  # a NULL row of another currency is excluded

    # The secondary (1931) is strict: pulling in the NULL row would double-count what belongs to 1930.
    for1931 = await scoped(ca1931, "SEK", False)
    assert tx1931 in for1931
    assert tx_null_sek not in for1931
    assert tx1930 not in for1931
