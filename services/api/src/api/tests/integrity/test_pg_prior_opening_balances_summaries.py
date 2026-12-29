"""Port of tests/pg/prior-opening-balances-summaries.pg.test.ts (4 cases; migration 20261024110000):
compute_prior_opening_balances reads the ledger's day summaries once the company is built, less the lines of the reversed,
storno and IB entries, and must return exactly what its line path returns, for every period start and filter.

The TS's line path (the ledger summaries hidden, rolled back) is a savepoint that deletes the company's
ledger_account_days_companies row and is rolled back. A signed-in caller is company_scope.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from itertools import count
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.companies.scoping import company_scope
from api.migration_providers.service import compute_prior_opening_balances
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  commit_checks,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  scalar,
  seed_company,
)
from api.tests.integrity.test_pg_derived_ib_untransferred_result import insert_misdated_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS = ("1229", "1510", "1930", "1940", "2081", "2099", "2440", "3001", "5010")
STARTS = (
  "2023-01-01",
  "2023-06-02",
  "2023-06-03",
  "2024-01-01",
  "2024-02-15",
  "2024-03-02",
  "2025-01-01",
  "2025-05-03",
  "2026-01-01",
  "2026-06-01",
)
P1, P2 = {"6": "P1"}, {"6": "P2"}
FILTERS: tuple[dict[str, str] | None, ...] = (None, P1, P2, {"1": " KS01 "}, {"1": "KS01"}, {"1": "KS01", "6": "P1"}, {}, {"6": "saknas"})

type Balances = list[tuple[str, str, str]]


def debit(account: str, amount: int | str, dimensions: dict[str, str] | None = None) -> Line:
  return Line(account, debit_amount=amount, dimensions=dimensions or {})


def credit(account: str, amount: int | str, dimensions: dict[str, str] | None = None) -> Line:
  return Line(account, credit_amount=amount, dimensions=dimensions or {})


def mirrored(lines: Sequence[Line]) -> list[Line]:
  return [Line(line.account_number, line.credit_amount, line.debit_amount, dimensions=line.dimensions) for line in lines]


class World:
  """FY2023-FY2026 without any linked IB verifikat, the shape of the large companies in production."""

  def __init__(self, session: AsyncSession, seeded: Seeded, years: dict[int, UUID]) -> None:
    self.session, self.s, self.years = session, seeded, years
    self._numbers = count(1)

  def year(self, year: int) -> Seeded:
    return Seeded(self.s.user_id, self.s.company_id, self.years[year])

  async def post(self, day: date, *lines: Line, source_type: str = "manual", reverses: UUID | None = None) -> UUID:
    return await insert_posted_journal_entry(
      self.session, self.year(day.year), voucher_number=next(self._numbers), entry_date=day, source_type=source_type, reverses_id=reverses, lines=lines
    )

  async def ib(self, day: date, *lines: Line) -> UUID:
    return await self.post(day, *lines, source_type="opening_balance")

  async def unposted(self, day: date, status: str, *lines: Line) -> None:
    entry_id = await insert_draft_journal_entry(self.session, self.year(day.year), voucher_number=next(self._numbers), entry_date=day)
    await insert_lines(self.session, entry_id, lines)
    await self.session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id AND status <> :s"), {"s": status, "id": entry_id})
    await commit_checks(self.session)

  async def storno(self, original: UUID, lines: Sequence[Line], day: date) -> UUID:
    reversal = await self.post(day, *mirrored(lines), source_type="storno", reverses=original)
    await self.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :r WHERE id = :id"), {"r": reversal, "id": original})
    return reversal

  async def prior_ib(self, start: str, dimensions: dict[str, str] | None = None) -> Balances:
    found = await compute_prior_opening_balances(self.session, self.s.company_id, start, dimensions)
    return sorted((row["account_number"], f"{row['debit'].normalize():f}", f"{row['credit'].normalize():f}") for row in found)

  @asynccontextmanager
  async def line_path(self) -> AsyncIterator[None]:
    """The summaries hidden, as for a company the build cron has not reached."""
    hidden = await self.session.begin_nested()
    await self.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": self.s.company_id})
    yield
    await hidden.rollback()

  async def every_read(self) -> dict[tuple[str, str], Balances]:
    """Every start and filter, as the company's owner."""
    async with company_scope(self.session, self.s.user_id, self.s.company_id):
      return {(start, str(dimensions)): await self.prior_ib(start, dimensions) for start in STARTS for dimensions in FILTERS}

  async def expect_both_paths_agree(self) -> None:
    summaries = await self.every_read()
    async with self.line_path():
      assert summaries == await self.every_read()


async def insert_accounts(session: AsyncSession, seeded: Seeded) -> None:
  for account in ACCOUNTS:
    kind = {"1": "asset", "2": "liability", "3": "revenue", "5": "expense"}[account[0]]
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, :number, :name, :class, :type, :balance) ON CONFLICT DO NOTHING
      """),
      {
        "u": seeded.user_id,
        "c": seeded.company_id,
        "number": account,
        "name": f"Konto {account}",
        "class": int(account[0]),
        "type": kind,
        "balance": "debit" if account[0] in "15" else "credit",
      },
    )


async def world(session: AsyncSession) -> World:
  """Every rule of prior_opening_balance_lines exercised."""
  seeded = await seed_company(session)
  years = {2026: seeded.fiscal_period_id}
  for year in (2023, 2024, 2025):
    years[year] = await insert_fiscal_period(
      session, seeded.user_id, seeded.company_id, name=str(year), period_start=date(year, 1, 1), period_end=date(year, 12, 31)
    )
  await insert_accounts(session, seeded)
  w = World(session, seeded, years)

  # The earliest IB: kept for 1930 and 2081, a project's IB on its own line.
  await w.ib(date(2023, 1, 1), debit("1930", 1000), debit("1930", "250.5", P1), credit("2081", "1250.5"))
  await w.post(date(2023, 3, 1), debit("1510", 500, {"1": " KS01 "}), credit("3001", 500, {"1": " KS01 "}))
  # A pair stornoed before every later start.
  pair = [debit("1930", 200, P1), credit("2440", 200)]
  await w.storno(await w.post(date(2023, 6, 1), *pair), pair, date(2023, 6, 2))
  # A later IB verifikat on accounts with an earlier one: never the earliest.
  await w.ib(date(2024, 1, 1), debit("1930", 1300), credit("2081", 1300))
  # 1229 is booked before its first IB, so that IB is dropped; so is 2099's, behind the 2023 result read as closed on
  # 2023-12-31.
  await w.post(date(2024, 2, 1), debit("1930", 50), credit("1229", 50))
  await w.ib(date(2025, 1, 1), credit("1229", 999, P2), debit("2099", 999, P2))
  # An IB verifikat reversed by its storno: neither counts.
  reversed_ib = [debit("1940", 75), credit("2081", 75)]
  await w.storno(await w.ib(date(2024, 6, 1), *reversed_ib), reversed_ib, date(2024, 6, 2))
  # A storno of a storno: the original and both stornos left out.
  twice = [debit("1510", 40, {"1": "KS01", "6": "P1"}), credit("3001", 40)]
  storno = await w.storno(await w.post(date(2025, 5, 1), *twice), twice, date(2025, 5, 2))
  await w.storno(storno, mirrored(twice), date(2025, 5, 3))
  # Marked as IB in bank reconciliation on a day that is not its year's first: both are history, never an IB of 1930 or
  # 2440, and the bank fee is in 2025's result.
  await w.ib(date(2025, 3, 10), debit("2440", 210), credit("1930", 210, P1))
  await w.ib(date(2025, 4, 1), debit("5010", 60), credit("1930", 60))
  # A pair across the 2026 start: the original reversed before it, its storno after.
  across = [debit("1930", 70, P2), credit("2440", 70)]
  await w.storno(await w.post(date(2025, 12, 20), *across), across, date(2026, 1, 5))
  # Booked in FY2026 but dated in 2025; a zero-amount line; a draft and a cancelled entry.
  await insert_misdated_entry(session, seeded.user_id, seeded.company_id, years[2026], date(2025, 12, 31), [debit("1510", 30), credit("2440", 30)])
  await w.post(date(2025, 7, 1), Line("1940"), debit("1930", 10), credit("2081", 10))
  await w.unposted(date(2025, 8, 1), "draft", debit("1930", 9), credit("2081", 9))
  await w.unposted(date(2025, 8, 2), "cancelled", debit("1930", 8), credit("2081", 8))
  await w.post(date(2026, 3, 1), debit("5010", 120, P1), credit("1930", 120, P1))
  return w


class TestComputePriorOpeningBalancesOnTheSummaries:
  async def test_returns_exactly_the_line_path_for_every_start_and_filter(self, session: AsyncSession) -> None:
    w = await world(session)
    assert await scalar(session, "SELECT EXISTS (SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c)", c=w.s.company_id)
    await w.expect_both_paths_agree()

    # The later 1930 IB and the reversed 1940 IB are ignored. FY2023 earned 500 and was never closed: it is read as closed
    # onto 2099 on 2023-12-31 (20261024140000). The IB balances.
    assert await w.prior_ib("2025-01-01") == [
      ("1229", "0", "50"),
      ("1510", "500", "0"),
      ("1930", "1300.5", "0"),
      ("2081", "0", "1250.5"),
      ("2099", "0", "500"),
    ]
    # A year on: 1229's and 2099's 2025 IB lines are dropped (activity before them), the two entries marked as IB are
    # history on 1930 and 2440, and the 60 kr bank fee is 2025's loss, read as closed onto 2099.
    assert await w.prior_ib("2026-01-01") == [
      ("1229", "0", "50"),
      ("1510", "530", "0"),
      ("1930", "1310.5", "270"),
      ("1940", "0", "0"),
      ("2081", "0", "1260.5"),
      ("2099", "60", "500"),
      ("2440", "210", "30"),
    ]
    # Across the start the original is reversed, so it is left out; the project's 2099 IB line went with the closing, and
    # the closing is untagged.
    assert await w.prior_ib("2026-01-01", P2) == []
    assert await w.prior_ib("2026-01-01", P1) == [("1930", "250.5", "210")]

  async def test_stays_exact_after_a_storno_an_inline_rattelse_and_a_date_change(self, session: AsyncSession) -> None:
    w = await world(session)
    company_id, user_id = w.s.company_id, w.s.user_id
    lines = [debit("1930", 333, P1), credit("2440", 333)]
    await w.storno(await w.post(date(2025, 9, 1), *lines), lines, date(2025, 9, 2))

    target = await w.post(date(2025, 10, 1), debit("1510", 1000), credit("2440", 1000))
    struck = await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '1510'", e=target)
    moved: dict[str, Any] = {"account_number": "1930", "debit_amount": 1000, "credit_amount": 0, "line_description": "Omföring"}
    await engine.correct_entry_lines_inline(session, company_id, str(target), [str(struck)], [moved], user_id)
    await engine.correct_entry_metadata(session, company_id, str(target), None, "2025-11-15", user_id)
    assert (await session.execute(text("SELECT * FROM public.ledger_account_days_drift(:c)"), {"c": company_id})).all() == []
    await w.expect_both_paths_agree()

  async def test_reads_the_summaries_once_the_company_is_built(self, session: AsyncSession) -> None:
    w = await world(session)
    # A summary row nudged by one krona shows on the summary path only.
    await session.execute(
      text("""
        UPDATE ledger_account_days SET debit = debit + 1
         WHERE ctid = (SELECT ctid FROM ledger_account_days
                        WHERE company_id = :c AND account_number = '1510' AND entry_date = '2023-03-01' LIMIT 1)
      """),
      {"c": w.s.company_id},
    )
    assert ("1510", "501", "0") in await w.prior_ib("2025-01-01")
    async with w.line_path():
      assert ("1510", "500", "0") in await w.prior_ib("2025-01-01")

  async def test_reads_the_rows_for_a_member_and_none_for_an_outsider(self, session: AsyncSession) -> None:
    w = await world(session)
    async with company_scope(session, w.s.user_id, w.s.company_id):
      member = await w.prior_ib("2026-01-01")
    assert member

    async with company_scope(session, await insert_user(session), w.s.company_id):
      assert await w.prior_ib("2026-01-01") == []
      async with w.line_path():
        assert await w.prior_ib("2026-01-01") == []
    # Without a signed-in user (a job, another service) nothing is checked.
    assert await w.prior_ib("2026-01-01") == member
