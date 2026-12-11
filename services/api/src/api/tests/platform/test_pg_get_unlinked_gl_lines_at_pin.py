"""get_unlinked_gl_lines at f55bc8614 (platform.delta.08): the composition of bank_account_unlinked_entries and
bank_account_unlinked_lines (20261129103517, api.reconciliation.candidates). A verifikat is unlinked on THIS account
when no bank row of this account settles it; a transfer whose only bank row sits on its other bank account is listed
with linked_elsewhere, and the narrowing and the lines keep the tenant guard."""

from datetime import date
from uuid import UUID

import pytest
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation.candidates import bank_account_unlinked_entries
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_cash_account, insert_posted_journal_entry, insert_transaction, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def transfer(session: AsyncSession, s: Seeded, voucher_number: int) -> UUID:
  """1 500 kr from the savings account (1940) to the bank account (1930)."""
  return await insert_posted_journal_entry(
    session,
    s,
    voucher_number=voucher_number,
    lines=[Line("1930", debit_amount=1500), Line("1940", credit_amount=1500)],
    entry_date=date(2026, 6, 10),
    description="Överföring sparkonto",
  )


class TestSecondLegOfATransfer:
  async def test_lists_the_leg_whose_bank_row_sits_on_the_other_account_as_linked_elsewhere(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1930")
    savings = await insert_cash_account(session, s.company_id, "1940")
    entry = await transfer(session, s, 1)
    await insert_transaction(
      session, s.company_id, s.user_id, amount=-1500, transaction_date=date(2026, 6, 10), journal_entry_id=entry, cash_account_id=savings
    )

    on_bank = await get_unlinked_gl_lines(session, s.company_id, "1930")
    assert [(r.journal_entry_id, r.linked_elsewhere, r.remaining_amount) for r in on_bank] == [(entry, True, None)]
    assert await get_unlinked_gl_lines(session, s.company_id, "1940") == []

  async def test_an_unheld_verifikat_is_not_linked_elsewhere(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1930")
    await insert_cash_account(session, s.company_id, "1940")
    entry = await transfer(session, s, 1)

    assert [(r.journal_entry_id, r.linked_elsewhere) for r in await get_unlinked_gl_lines(session, s.company_id, "1930")] == [(entry, False)]
    assert [(r.journal_entry_id, r.linked_elsewhere) for r in await get_unlinked_gl_lines(session, s.company_id, "1940")] == [(entry, False)]


class TestNarrowingSource:
  async def test_reads_the_same_verifikat_from_journal_entries_before_the_ledger_index_is_built(self, session: AsyncSession) -> None:
    """A new company is indexed (ledger_days_company_insert), so the other cases read ledger_account_entries; without
    the company's ledger_account_days_companies row the narrowing reads journal_entries."""
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1930")
    savings = await insert_cash_account(session, s.company_id, "1940")
    entry = await transfer(session, s, 1)
    other = await transfer(session, s, 2)
    await insert_transaction(
      session, s.company_id, s.user_id, amount=-1500, transaction_date=date(2026, 6, 10), journal_entry_id=other, cash_account_id=savings
    )
    indexed = await bank_account_unlinked_entries(session, s.company_id, "1940", None, None)

    await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": s.company_id})
    assert await bank_account_unlinked_entries(session, s.company_id, "1940", None, None) == indexed == [entry]
    assert [r.journal_entry_id for r in await get_unlinked_gl_lines(session, s.company_id, "1940")] == [entry]


class TestTenantGuard:
  async def test_a_signed_in_non_member_gets_no_ids_and_no_rows(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await transfer(session, s, 1)
    assert len(await bank_account_unlinked_entries(session, s.company_id, "1930", None, None)) == 1

    async with as_user(session, await insert_user(session)):
      assert await bank_account_unlinked_entries(session, s.company_id, "1930", None, None) == []
      assert await get_unlinked_gl_lines(session, s.company_id, "1930") == []

    async with as_user(session, s.user_id):
      assert len(await get_unlinked_gl_lines(session, s.company_id, "1930")) == 1
