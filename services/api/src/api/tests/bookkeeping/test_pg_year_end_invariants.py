"""Port of src/lib/core/bookkeeping/__tests__/year-end-invariants.pg.test.ts (6 cases): the database guarantees behind
executeYearEndClosing's invariants.

  1. A closing entry must balance to the öre: the balance trigger refuses anything else on draft -> posted.
  2. A refused commit leaves the row a draft with no voucher number.

Accounted ran `SELECT commit_journal_entry(...)` in autocommit, so the deferred balance trigger fired at the end of
that statement's transaction and the whole call failed. Here the commit is the Python service
(api.bookkeeping.journal_rpc, db_objects python_service) inside the test's transaction: the commit and
`commit_checks()` (the deferred triggers fired where COMMIT would fire them) run in one savepoint, whose rollback is
the failed transaction. lib/bokslut/rounding re-exports lib/money's roundOre and ORE_TOLERANCE: api.money here.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import journal_rpc
from api.money import ORE_TOLERANCE, round_ore
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_draft_journal_entry, insert_fiscal_period, insert_lines, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _commit(session: AsyncSession, s: Seeded, entry_id: UUID) -> None:
  await journal_rpc.commit_journal_entry(session, s.company_id, entry_id)
  await commit_checks(session)


@asynccontextmanager
async def _rejected(session: AsyncSession) -> AsyncIterator[None]:
  """The block must fail in the database (the RPC's own refusal or the deferred trigger); it runs in a savepoint."""
  with pytest.raises((DBAPIError, journal_rpc.RpcError)):
    async with session.begin_nested():
      yield


async def _net(session: AsyncSession, s: Seeded, period_id: UUID, accounts_like: str) -> dict[str, Decimal]:
  rows = (
    await session.execute(
      text("""
        SELECT l.account_number, COALESCE(SUM(l.debit_amount - l.credit_amount), 0)
          FROM journal_entry_lines l
          JOIN journal_entries je ON je.id = l.journal_entry_id
         WHERE je.company_id = :c AND je.fiscal_period_id = :p AND je.status = 'posted' AND l.account_number LIKE :like
         GROUP BY l.account_number
      """),
      {"c": s.company_id, "p": period_id, "like": accounts_like},
    )
  ).all()
  return {row[0]: round_ore(row[1]) for row in rows}


async def test_closing_entry_must_balance_to_the_ore(session: AsyncSession) -> None:
  s = await seed_company(session)
  # A closing-style 3001 -> 2099 transfer that is off by one öre.
  entry_id = await insert_draft_journal_entry(session, s, entry_date=date(2026, 12, 31), description="Årsbokslut (unbalanced)")
  await insert_lines(session, entry_id, (Line("3001", credit_amount=Decimal("1000.00")), Line("2099", debit_amount=Decimal("1000.01"))))

  async with _rejected(session):
    await _commit(session, s, entry_id)

  # DB state unchanged: entry still draft, no voucher assigned.
  row = (await session.execute(text("SELECT status, voucher_number FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
  assert row[0] == "draft"
  assert int(row[1]) == 0


async def test_balanced_closing_entry_commits_cleanly_and_zeros_class_3_net(session: AsyncSession) -> None:
  s = await seed_company(session)
  revenue = await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 1), description="Revenue")
  await insert_lines(session, revenue, (Line("1930", debit_amount=Decimal("5000.00")), Line("3001", credit_amount=Decimal("5000.00"))))
  await _commit(session, s, revenue)

  close = await insert_draft_journal_entry(session, s, entry_date=date(2026, 12, 31), description="Årsbokslut")
  await insert_lines(session, close, (Line("3001", debit_amount=Decimal("5000.00")), Line("2099", credit_amount=Decimal("5000.00"))))
  await _commit(session, s, close)

  net = sum((await _net(session, s, s.fiscal_period_id, "3%")).values(), Decimal(0))
  assert abs(round_ore(net)) <= ORE_TOLERANCE


async def test_result_appropriation_omforing_zeros_the_carried_forward_2099_in_the_new_period(session: AsyncSession) -> None:
  # The closing entry lands in year N; the omföring (2099 -> 2098) is posted in the separate next period, dated its
  # first day.
  s = await seed_company(session)
  close = await insert_draft_journal_entry(session, s, entry_date=date(2026, 12, 31), description="Årsbokslut")
  await insert_lines(session, close, (Line("3001", debit_amount=Decimal("5000.00")), Line("2099", credit_amount=Decimal("5000.00"))))
  await _commit(session, s, close)

  next_period = await insert_fiscal_period(session, s.user_id, s.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))

  ib = await insert_draft_journal_entry(
    session, s, fiscal_period_id=next_period, entry_date=date(2027, 1, 1), description="Ingående balans", source_type="opening_balance"
  )
  await insert_lines(session, ib, (Line("1930", debit_amount=Decimal("5000.00")), Line("2099", credit_amount=Decimal("5000.00"))))
  await _commit(session, s, ib)

  omforing = await insert_draft_journal_entry(
    session,
    s,
    fiscal_period_id=next_period,
    entry_date=date(2027, 1, 1),
    description="Omföring av föregående års resultat (2099 → 2098)",
    source_type="result_appropriation",
  )
  await insert_lines(session, omforing, (Line("2099", debit_amount=Decimal("5000.00")), Line("2098", credit_amount=Decimal("5000.00"))))
  await _commit(session, s, omforing)

  net = await _net(session, s, next_period, "209%")
  assert abs(net.get("2099", Decimal(0))) <= ORE_TOLERANCE
  assert net["2098"] == Decimal(-5000)


async def test_rejects_a_one_ore_ib_ub_style_discrepancy_in_opening_balance_lines(session: AsyncSession) -> None:
  s = await seed_company(session)
  ib = await insert_draft_journal_entry(session, s, entry_date=date(2026, 1, 1), description="Ingående balans (skewed)")
  await insert_lines(session, ib, (Line("1930", debit_amount=Decimal("1234.56")), Line("2099", credit_amount=Decimal("1234.57"))))

  async with _rejected(session):
    await _commit(session, s, ib)

  status = (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": ib})).scalar_one()
  assert status == "draft"


async def test_exposes_a_half_ore_tolerance() -> None:
  assert Decimal("0.005") == ORE_TOLERANCE
  assert round_ore(1.005) == Decimal("1.01")


async def test_uuid_helper_is_available() -> None:
  assert len(str(uuid4())) == 36
