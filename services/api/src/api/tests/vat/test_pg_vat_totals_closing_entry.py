"""Port of tests/pg/vat-totals-closing-entry.pg.test.ts: the resultatavslut must not reach a momsdeklaration.

The closing verifikat posts the mirror image of every P&L account into 2099 inside the same fiscal period, and revenue
accounts drive rutor 05, 39 and 40: before migration 20260729110000 a VAT period holding the year's end reported negated
turnover once the year was closed. Pinned here:

- a posted closing entry named by fiscal_periods.closing_entry_id is dropped;
- the month with the real sale is untouched;
- a reversed closing entry is kept together with its storno, so the pair nets to zero;
- a year_end entry that is not the linked closing entry stays: avskrivningar, periodiseringsfond and skatt share the source_type;
- vat_settlement entries are still left out.

Every answer is compared with Accounted's own SQL (twins.py), with the company's ledger summaries built and not built."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Line, Seeded, insert_posted_bank_journal_entry, insert_posted_journal_entry, insert_transaction, scalar, seed_company
from api.tests.vat.twins import balance_of, totals_of
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]

# The ruta accounts hold revenue AND VAT accounts; the net accounts are the momsredovisning pair, not the output VAT: an entry
# with a line in each is a settlement by shape and leaves the totals.
RUTA_ACCOUNTS = ["3001", "3308", "2611", "2641"]
NET_ACCOUNTS = ["2650", "1650"]
JANUARY = (date(2026, 1, 1), date(2026, 1, 31))
DECEMBER = (date(2026, 12, 1), date(2026, 12, 31))
WHOLE_YEAR = (date(2026, 1, 1), date(2026, 12, 31))
SALE = 800_000


async def net_credit(session: AsyncSession, seed: Seeded, account: str, span: tuple[date, date]) -> Decimal:
  """Net credit on an account, the orientation a revenue ruta reports."""
  payload = await totals_of(session, seed.company_id, *span, [*RUTA_ACCOUNTS, *NET_ACCOUNTS], RUTA_ACCOUNTS, NET_ACCOUNTS)
  debit, credit = balance_of(payload, account)
  return credit - debit


async def close_year(session: AsyncSession, *, reversed_: bool = False) -> tuple[Seeded, UUID]:
  """One EU services sale in January, then a December resultatavslut that debits the same revenue account. The year stays open:
  enforce_period_lock refuses entries in a closed one, and the read asks for closing_entry_id, never is_closed."""
  seed = await seed_company(session)
  sold = date(2026, 1, 16)
  await insert_posted_bank_journal_entry(
    session,
    seed,
    transaction_id=await insert_transaction(session, seed.company_id, seed.user_id, amount=Decimal(SALE), transaction_date=sold),
    voucher_number=1,
    lines=[Line("1930", debit_amount=SALE), Line("3308", credit_amount=SALE)],
    entry_date=sold,
  )
  closing = await insert_posted_journal_entry(
    session,
    seed,
    voucher_number=2,
    lines=[Line("3308", debit_amount=SALE), Line("2099", credit_amount=SALE)],
    entry_date=date(2026, 12, 31),
    source_type="year_end",
  )
  await session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :e WHERE id = :p"), {"e": closing, "p": seed.fiscal_period_id})
  if reversed_:
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :e"), {"e": closing})
  return seed, closing


async def test_drops_a_posted_resultatavslut_from_the_closing_month(session: AsyncSession) -> None:
  seed, _ = await close_year(session)
  assert await net_credit(session, seed, "3308", DECEMBER) == 0


async def test_leaves_the_month_with_the_real_sale_untouched(session: AsyncSession) -> None:
  seed, _ = await close_year(session)
  assert await net_credit(session, seed, "3308", JANUARY) == SALE


async def test_reports_the_full_year_once_not_zero_across_the_whole_period(session: AsyncSession) -> None:
  seed, _ = await close_year(session)
  assert await net_credit(session, seed, "3308", WHOLE_YEAR) == SALE


async def test_keeps_a_reversed_closing_entry_so_it_still_nets_against_its_storno(session: AsyncSession) -> None:
  seed, closing = await close_year(session, reversed_=True)
  await insert_posted_journal_entry(
    session,
    seed,
    voucher_number=3,
    lines=[Line("3308", credit_amount=SALE), Line("2099", debit_amount=SALE)],
    entry_date=date(2026, 12, 31),
    source_type="storno",
    reverses_id=closing,
  )
  assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :e", e=closing) == "reversed"
  assert await net_credit(session, seed, "3308", DECEMBER) == 0


async def test_keeps_year_end_entries_that_are_not_the_linked_closing_entry(session: AsyncSession) -> None:
  seed, _ = await close_year(session)
  await insert_posted_journal_entry(
    session,
    seed,
    voucher_number=4,
    lines=[Line("3001", credit_amount=10_000), Line("2611", credit_amount=2_500), Line("1930", debit_amount=12_500)],
    entry_date=date(2026, 12, 30),
    source_type="year_end",
  )
  assert await net_credit(session, seed, "3001", DECEMBER) == 10_000
  assert await net_credit(session, seed, "2611", DECEMBER) == 2_500


async def test_still_excludes_vat_settlement_entries(session: AsyncSession) -> None:
  seed, _ = await close_year(session)
  await insert_posted_journal_entry(
    session,
    seed,
    voucher_number=5,
    lines=[Line("2611", debit_amount=5_000), Line("1930", credit_amount=5_000)],
    entry_date=date(2026, 1, 20),
    source_type="vat_settlement",
  )
  assert await net_credit(session, seed, "2611", JANUARY) == 0
