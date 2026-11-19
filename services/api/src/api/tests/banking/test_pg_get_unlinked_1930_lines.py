"""Port of tests/pg/get_unlinked_1930_lines.pg.test.ts (4): get_unlinked_gl_lines (renamed from
get_unlinked_1930_lines in 20260519120000; the python_service port api.common.gl_lines, platform.tests.02) excludes
opening_balance and storno vouchers from the unmatched-1930 set, keeps posted bank-import, manual and correction
vouchers, filters by date range and scopes by company. The SQL ran on the superuser pool; the port runs on the
trusted server path (no user in the session context)."""

from datetime import date
from uuid import UUID

import pytest
from api.common.gl_lines import get_unlinked_gl_lines
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company,
  insert_fiscal_period,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed(session: AsyncSession, name: str = "Test AB") -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name=name)
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))


async def posted(session: AsyncSession, s: Seeded, *, entry_date: date, source_type: str, voucher_number: int, amount: int = 1000) -> UUID:
  """A posted verifikat on 1930 + 2091 (balanserad vinst/förlust, the realistic counterpart of an IB on a bank
  account); a bank_transaction one carries its source transaction's booking context, as the TS fixture."""
  lines = [Line("1930", debit_amount=amount), Line("2091", credit_amount=amount)]
  if source_type == "bank_transaction":
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=amount, transaction_date=entry_date)
    return await insert_posted_bank_journal_entry(
      session, s, transaction_id=tx, voucher_number=voucher_number, lines=lines, entry_date=entry_date, description=f"Test {source_type}"
    )
  return await insert_posted_journal_entry(
    session, s, voucher_number=voucher_number, lines=lines, entry_date=entry_date, description=f"Test {source_type}", source_type=source_type
  )


class TestGetUnlinkedGlLinesOpeningBalanceExclusion:
  async def test_excludes_opening_balance_vouchers_from_the_unmatched_1930_set(self, session: AsyncSession) -> None:
    s = await seed(session)
    await posted(session, s, entry_date=date(2026, 1, 1), source_type="opening_balance", voucher_number=1, amount=50000)
    bank_entry = await posted(session, s, entry_date=date(2026, 3, 15), source_type="bank_transaction", voucher_number=2, amount=1500)
    manual_entry = await posted(session, s, entry_date=date(2026, 4, 20), source_type="manual", voucher_number=3, amount=200)

    found = await get_unlinked_gl_lines(session, s.company_id)
    ids = {r.journal_entry_id for r in found}
    assert bank_entry in ids
    assert manual_entry in ids
    assert not any(r.source_type == "opening_balance" for r in found)

  async def test_excludes_storno_vouchers_but_offers_an_unlinked_correction_voucher(self, session: AsyncSession) -> None:
    s = await seed(session)
    await posted(session, s, entry_date=date(2026, 5, 2), source_type="storno", voucher_number=20, amount=25000)
    correction = await posted(session, s, entry_date=date(2026, 5, 2), source_type="correction", voucher_number=21, amount=25000)
    bank_entry = await posted(session, s, entry_date=date(2026, 5, 3), source_type="bank_transaction", voucher_number=22, amount=1500)

    found = await get_unlinked_gl_lines(session, s.company_id)
    ids = {r.journal_entry_id for r in found}
    assert bank_entry in ids
    assert not any(r.source_type == "storno" for r in found)
    assert correction in ids

  async def test_still_applies_date_from_date_to_filtering(self, session: AsyncSession) -> None:
    s = await seed(session)
    await posted(session, s, entry_date=date(2026, 2, 1), source_type="bank_transaction", voucher_number=10)
    await posted(session, s, entry_date=date(2026, 8, 1), source_type="bank_transaction", voucher_number=11)

    found = sorted(await get_unlinked_gl_lines(session, s.company_id, date_from=date(2026, 7, 1), date_to=date(2026, 12, 31)), key=lambda r: r.entry_date)
    assert len(found) == 1
    assert found[0].entry_date.isoformat() == "2026-08-01"

  async def test_scopes_to_the_requested_company_only(self, session: AsyncSession) -> None:
    a = await seed(session, "A")
    b = await seed(session, "B")
    await posted(session, a, entry_date=date(2026, 3, 1), source_type="bank_transaction", voucher_number=1)
    await posted(session, b, entry_date=date(2026, 3, 1), source_type="bank_transaction", voucher_number=1)

    assert len(await get_unlinked_gl_lines(session, a.company_id)) == 1
    assert len(await get_unlinked_gl_lines(session, b.company_id)) == 1
