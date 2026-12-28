"""Port of src/lib/invoices/__tests__/rot-rut-link-voucher-many-candidates.test.ts (2):
list_rot_rut_payout_voucher_candidates when many verifikat credit 1513 since the begäran.

The TS read the entries and the settled begäran by id through a gateway with a URL limit, 100 ids at a time, under
PostgREST's 1000-row cap; the port is one SQL statement, so those request-shape assertions have no counterpart. What they
protected is kept: the newest 50 unsettled verifikat are offered, and no settled one, however many begäran name them."""

from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices.rot_rut_link_voucher import list_rot_rut_payout_voucher_candidates
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.ledger.conftest import insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENTRIES = 250

# Verifikat n: a payout of 100 + n kr booked by hand, 1930 against 1513.
_ENTRIES = """
  INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, entry_date, description, source_type, status, voucher_series, voucher_number)
  SELECT gen_random_uuid(), :u, :c, :p, DATE '2026-09-30', 'RUT utbetalning ' || n, 'manual', 'posted', 'A', n FROM generate_series(1, :count) AS n
"""
_LINES = """
  INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order)
  SELECT je.id, l.account, CASE WHEN l.account = '1930' THEN 100 + je.voucher_number ELSE 0 END,
         CASE WHEN l.account = '1513' THEN 100 + je.voucher_number ELSE 0 END, l.sort
    FROM journal_entries je CROSS JOIN (VALUES ('1930', 0), ('1513', 1)) AS l(account, sort) WHERE je.company_id = :c
"""
_SETTLED = """
  INSERT INTO rot_rut_payout_requests (company_id, user_id, deduction_type, name, status, requested_total, file_name, settlement_journal_entry_id)
  SELECT :c, :u, 'rut', 'RUT ' || n, 'paid', 100, 'rut.xml', je.id
    FROM journal_entries je CROSS JOIN generate_series(1, :count) AS n WHERE je.company_id = :c AND je.voucher_number = :number
"""


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User) -> None:
  period = await insert_period(session, company, user.id)
  async with replica(session):
    await session.execute(text(_ENTRIES), {"u": user.id, "c": company, "p": period, "count": ENTRIES})
    await session.execute(text(_LINES), {"c": company})


async def settle(session: AsyncSession, company: UUID, user: User, number: int, count: int = 1) -> None:
  async with replica(session):
    await session.execute(text(_SETTLED), {"c": company, "u": user.id, "number": number, "count": count})


@pytest.mark.usefixtures("books")
class TestManyVerifikatCredit1513:
  async def test_offers_the_newest_unsettled_ones(self, session: AsyncSession, company: UUID, user: User) -> None:
    for number in (250, 240, 200):
      await settle(session, company, user, number)
    data = await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25")
    offered = [n for n in range(249, 197, -1) if n not in (240, 200)]
    assert len(offered) == 50
    assert [c["voucher_number"] for c in data] == offered
    newest = await session.scalar(text("SELECT id FROM journal_entries WHERE company_id = :c AND voucher_number = 249"), {"c": company})
    assert data[0] == {
      "journal_entry_id": str(newest),
      "entry_date": "2026-09-30",
      "voucher_series": "A",
      "voucher_number": 249,
      "description": "RUT utbetalning 249",
      "bank_amount": 349,
      "receivable_credit": 349,
      "share_credit": 0,
    }

  async def test_offers_no_used_verifikat_again_however_many_begaran_it_settled(self, session: AsyncSession, company: UUID, user: User) -> None:
    await settle(session, company, user, 249, 1000)
    await settle(session, company, user, 248)
    offered = [c["voucher_number"] for c in await list_rot_rut_payout_voucher_candidates(session, company, "2026-08-25")]
    assert 250 in offered
    assert 249 not in offered
    assert 248 not in offered
