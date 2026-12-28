"""Port of tests/pg/ledger-account-days.pg.test.ts (migrations 20261023093900_ledger_account_days and
20261023093940_ledger_report_pages): the ledger summaries stay equal to the journal through every write path, and every reader gives
the numbers of the lines.

Differences from the TS:

- The write paths are the engine's (correct_entry_lines_inline, correct_entry_metadata, delete_last_voucher) and
  retag_line_dimensions, the ports of the RPCs the TS called.
- asOwner's "raw path" is the company taken off ledger_account_days_companies inside a savepoint. get_general_ledger_account_page and
  get_general_ledger_lines read the lines on both; the suite holds them to the journal either way.
- ledger_period_account_days is inlined in its readers, so the entry left out twice is given to them as the year-end chain.
- There are no database roles (PLAN 4.1 step 4): a member's read is the company scope and the readers' member guard, and the refused
  INSERT and EXECUTE of the `authenticated` role have no counterpart.
- The two open transactions run on a scratch database, where they commit.
"""

import json
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import pairwise, product
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, journal_register_rpc, trial_balance_aggregates
from api.bookkeeping.trial_balance_aggregates import get_trial_balance_aggregates
from api.closing import service as closing
from api.companies.scoping import company_scope
from api.dimensions.cross_report import get_dimension_pnl_buckets
from api.dimensions.retag_service import retag_line_dimensions
from api.models.ledger import LedgerDimensionDay
from api.models.reports import LedgerAccountDay, LedgerAccountDaysCompany, LedgerAccountEntry, LedgerTagsetDay, LedgerTagsetDaysCompany
from api.reports import general_ledger, ledger_account_days, ledger_tagset_days
from api.reports.kpi_aggregates import fetch_kpi_aggregates
from api.tests.fixtures.pg import Line, Seeded, as_user, commit_checks, insert_draft_journal_entry, insert_fiscal_period, insert_lines, scalar, seed_company
from api.tests.fixtures.pg import post as post_entry
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import CursorResult, delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

ACCOUNTS = ("1229", "1510", "1930", "2081", "2099", "2611", "3001", "5010", "5420", "7832", "8310", "8410", "8990")
SUMMARIES = ("ledger_account_days_companies", "ledger_account_days", "ledger_dimension_days", "ledger_account_entries")

Dims = dict[str, str]
Row = dict[str, Any]


@dataclass
class World:
  session: AsyncSession
  seeded: Seeded
  prior_period_id: UUID
  ib_id: UUID = field(init=False)

  @property
  def company_id(self) -> UUID:
    return self.seeded.company_id

  @property
  def period_id(self) -> UUID:
    return self.seeded.fiscal_period_id

  async def post(
    self,
    day: str,
    number: int,
    *lines: Line,
    source_type: str = "manual",
    series: str | None = "A",
    period_id: UUID | None = None,
    reverses_id: UUID | None = None,
  ) -> UUID:
    """A draft with lines, then posted. A series of None is a legacy row without one, which the reports read as A."""
    entry_id = await insert_draft_journal_entry(
      self.session,
      self.seeded,
      entry_date=date.fromisoformat(day),
      voucher_number=number,
      voucher_series=series or "A",
      source_type=source_type,
      fiscal_period_id=period_id,
    )
    if series is None:
      await self.session.execute(text("UPDATE journal_entries SET voucher_series = NULL WHERE id = :id"), {"id": entry_id})
    if reverses_id is not None:
      await self.session.execute(text("UPDATE journal_entries SET reverses_id = :r WHERE id = :id"), {"id": entry_id, "r": reverses_id})
    await insert_lines(self.session, entry_id, lines)
    await post_entry(self.session, entry_id)
    await commit_checks(self.session)
    return entry_id

  async def storno(self, original: UUID, lines: Sequence[Line], day: str, number: int) -> UUID:
    mirrored = [Line(x.account_number, x.credit_amount, x.debit_amount, dimensions=x.dimensions) for x in lines]
    storno_id = await self.post(day, number, *mirrored, source_type="storno", reverses_id=original)
    await self.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"id": original, "s": storno_id})
    return storno_id

  async def drift(self) -> list[Row]:
    rows = await self.session.execute(text("SELECT * FROM public.ledger_account_days_drift(:c)"), {"c": self.company_id})
    return [dict(row) for row in rows.mappings()]

  async def line_id(self, entry_id: UUID, account: str) -> str:
    return str(await scalar(self.session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = :a", e=entry_id, a=account))

  @asynccontextmanager
  async def as_owner(self, *, raw: bool = False) -> AsyncIterator[None]:
    """The block runs as the company's owner, with the summaries hidden from the readers (raw) or not."""
    async with self.session.begin_nested() as savepoint:
      if raw:
        await self.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": self.company_id})
      async with as_user(self.session, self.seeded.user_id, self.company_id):
        yield
      await savepoint.rollback()


async def world(session: AsyncSession) -> World:
  """One aktiebolag, FY2026 with an IB verifikat, sales and costs tagged on two dimensions, class 8 lines on both sides, a year_end
  depreciation tagged KS01, a resultatavslut-shaped manual entry on the last day, and the storno of last year's year_end entry."""
  s = await seed_company(session)
  prior = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      SELECT :u, :c, n, 'Konto ' || n, left(n, 1)::int,
             CASE WHEN n < '2000' THEN 'asset' WHEN n < '3000' THEN 'liability' WHEN n < '4000' THEN 'revenue' ELSE 'expense' END,
             CASE WHEN n < '2000' OR n >= '4000' THEN 'debit' ELSE 'credit' END
      FROM unnest(CAST(:accounts AS text[])) AS a(n)
      ON CONFLICT DO NOTHING
    """),
    {"u": s.user_id, "c": s.company_id, "accounts": list(ACCOUNTS)},
  )
  w = World(session, s, prior)
  w.ib_id = await w.post("2026-01-01", 1, Line("1930", 5000), Line("2081", 0, 5000), source_type="opening_balance")
  await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": w.ib_id, "p": w.period_id})
  await w.post(
    "2026-03-10",
    2,
    Line("1510", 1250),
    Line("3001", 0, "1000.5", dimensions={"1": "KS01"}),
    Line("3001", "0.5", dimensions={"1": " KS01 "}),
    Line("2611", 0, 250),
  )
  await w.post("2026-04-02", 3, Line("5010", 800, dimensions={"1": "KS02", "6": "P1"}), Line("1930", 0, 800))
  await w.post("2026-05-05", 4, Line("8410", 100), Line("1930", 0, 100), Line("1930", 30), Line("8310", 0, 30))
  await w.post("2026-12-31", 5, Line("7832", 500, dimensions={"1": "KS01"}), Line("1229", 0, 500), source_type="year_end")
  # Resultatavslut by shape: last day, only result accounts against 2099.
  await w.post("2026-12-31", 6, Line("3001", 1000), Line("2099", 0, 1000))
  # An omföring through 8990 (Resultat), as some earlier systems book it: årets resultat, not in the KPI months.
  await w.post("2026-11-30", 1, Line("8990", 40), Line("2099", 0, 40), series="C")
  # Last year's year_end entry, reversed by a storno booked this year.
  ye2025 = (Line("7832", 200, dimensions={"1": "KS01"}), Line("1229", 0, 200))
  await w.storno(await w.post("2025-12-31", 1, *ye2025, source_type="year_end", period_id=prior), ye2025, "2026-01-15", 7)
  return w


def as_date(day: str | None) -> date | None:
  return date.fromisoformat(day) if day else None


async def reader_outputs(w: World) -> dict[str, Any]:
  session, company_id = w.session, w.company_id
  ranges = [(None, None), ("2026-03-01", "2026-06-30"), ("2026-01-01", "2026-03-31"), ("2026-12-31", "2026-12-31")]
  filters: list[Dims | None] = [None, {"1": "KS01"}, {"1": " KS01 "}, {"6": "P1"}, {"1": "KS02", "6": "P1"}, {}]
  out: dict[str, Any] = {}
  for year, period in (("2026", w.period_id), ("2025", w.prior_period_id)):
    for mode, (start, end), ob, dims in product(("include", "exclude-final", "exclude-all-year-end"), ranges, (None, w.ib_id), filters):
      rows = await get_trial_balance_aggregates(session, company_id, period, mode, as_date(start), as_date(end), ob, dims)
      out[tb_key(year, mode, start, end, ob, dims)] = rows
    for ob in (None, w.ib_id):
      out[f"kpi {year} ob={ob}"] = await fetch_kpi_aggregates(session, company_id, period, ob)
    for dim, (start, end) in product(("1", "6", "9"), ranges):
      out[f"dimpnl {year} {dim} {start}-{end}"] = await get_dimension_pnl_buckets(session, company_id, period, dim, as_date(start), as_date(end))
  return out


def tb_key(year: str, mode: str, start: str | None, end: str | None, ob: UUID | None, dims: Dims | None) -> str:
  return f"tb {year} {mode} {start}-{end} ob={ob} dims={json.dumps(dims)}"


class TestKeptEqualToTheJournal:
  async def test_a_new_company_starts_built_and_the_fixture_ledger_has_no_drift(self, session: AsyncSession) -> None:
    w = await world(session)
    assert await scalar(session, "SELECT count(*) FROM ledger_account_days_companies WHERE company_id = :c", c=w.company_id) == 1
    assert await w.drift() == []
    assert await scalar(session, "SELECT count(*) FROM ledger_dimension_days WHERE company_id = :c AND line_count > 0", c=w.company_id) > 0

  async def test_stays_equal_through_storno_inline_rattelse_a_date_change_and_a_dimension_retag(self, session: AsyncSession) -> None:
    w = await world(session)
    lines = (Line("5010", 300, dimensions={"1": "KS02"}), Line("1930", 0, 300))
    entry = await w.post("2026-06-01", 8, *lines)
    assert await w.drift() == []
    await w.storno(entry, lines, "2026-06-03", 9)
    assert await w.drift() == []

    target = await w.post("2026-07-01", 10, Line("5010", 1000, dimensions={"6": "P1"}), Line("1930", 0, 1000))
    added = [{"account_number": "5420", "debit_amount": 1000, "credit_amount": 0, "line_description": "Programvara"}]
    await engine.correct_entry_lines_inline(session, w.company_id, str(target), [await w.line_id(target, "5010")], added, w.seeded.user_id)
    assert await w.drift() == []

    await engine.correct_entry_metadata(session, w.company_id, str(target), None, "2026-07-20", w.seeded.user_id)
    assert await scalar(session, "SELECT entry_date FROM journal_entries WHERE id = :e", e=target) == date(2026, 7, 20)
    assert await w.drift() == []

    dimension_id = await scalar(
      session,
      """
      INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, is_active) VALUES (:c, 1, 'Dim 1', true, false, true)
      ON CONFLICT (company_id, sie_dim_no) DO UPDATE SET is_active = true RETURNING id
      """,
      c=w.company_id,
    )
    await session.execute(
      text("INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active) VALUES (:c, :d, 'KS01', 'KS01', true)"),
      {"c": w.company_id, "d": dimension_id},
    )
    retagged = await retag_line_dimensions(session, w.company_id, await w.line_id(target, "5420"), {"1": "KS01"}, "Fel projekt", w.seeded.user_id)
    assert retagged["changed"] is True
    assert await w.drift() == []

  async def test_stays_equal_when_the_last_verifikat_is_deleted(self, session: AsyncSession) -> None:
    w = await world(session)
    last = await w.post("2026-09-01", 8, Line("5010", 400, dimensions={"1": "KS01"}), Line("1930", 0, 400))
    await session.execute(
      text("""
        INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :p, 'A', 8)
        ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = 8
      """),
      {"u": w.seeded.user_id, "c": w.company_id, "p": w.period_id},
    )
    async with as_user(session, w.seeded.user_id, w.company_id):
      assert (await engine.delete_last_voucher(session, w.company_id, str(last)))["deleted"] is True
    assert await w.drift() == []

  async def test_builds_an_existing_company_from_its_journal_and_a_rebuild_changes_nothing(self, session: AsyncSession) -> None:
    w = await world(session)
    for table in SUMMARIES:
      await session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": w.company_id})
    assert await w.drift() != []
    # Pending, with its size, so the cron can leave a large company for the night.
    pending = await ledger_account_days.ledger_account_days_pending(session, 100_000)
    assert dict(pending)[w.company_id] == 9
    counts = [count for _, count in pending]
    assert counts == sorted(counts)

    for _ in range(2):
      await ledger_account_days.build_ledger_account_days(session, w.company_id)
      assert await w.drift() == []
      assert await scalar(session, "SELECT count(*) FROM ledger_account_days_companies WHERE company_id = :c", c=w.company_id) == 1


async def test_counts_each_verifikats_lines_per_account_and_drift_sees_a_missing_row(session: AsyncSession) -> None:
  w = await world(session)
  entry = await w.post("2026-06-01", 8, Line("5010", 300), Line("5010", 200), Line("1930", 0, 500))
  located = select(LedgerAccountEntry.account_number, LedgerAccountEntry.line_count, LedgerAccountEntry.voucher_number)
  rows = await session.execute(located.where(LedgerAccountEntry.journal_entry_id == entry).order_by(LedgerAccountEntry.account_number))
  assert [tuple(row) for row in rows] == [("1930", 1, 8), ("5010", 2, 8)]

  await session.execute(text("DELETE FROM ledger_account_entries WHERE journal_entry_id = :e AND account_number = '1930'"), {"e": entry})
  [missing] = await w.drift()
  seen = {key: missing[key] for key in ("journal_entry_id", "account_number", "stored_line_count", "journal_line_count")}
  assert seen == {"journal_entry_id": entry, "account_number": "1930", "stored_line_count": None, "journal_line_count": 1}

  await ledger_account_days.build_ledger_account_days(session, w.company_id)
  assert await w.drift() == []


@pytest.fixture
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "ledger_account_days") as url:
    yield url


class TestWritersNeverQueueOnEachOther:
  async def test_posts_two_verifikat_on_the_same_account_and_day_in_two_open_transactions_without_waiting(self, scratch_url: str) -> None:
    db = create_async_engine(scratch_url)
    sessions = async_sessionmaker(db, expire_on_commit=False)
    try:
      async with sessions() as seed:
        w = await world(seed)
        await seed.commit()
      async with sessions() as a, sessions() as b:
        for writer, number in ((a, 20), (b, 21)):
          await writer.execute(text("SET LOCAL lock_timeout = '500ms'"))
          entry = await insert_draft_journal_entry(writer, w.seeded, entry_date=date(2026, 8, 1), description="Samma dag", voucher_number=number)
          await insert_lines(writer, entry, (Line("5010", 100), Line("1930", 0, 100)))
          await post_entry(writer, entry)
        await a.commit()
        await b.commit()
      async with sessions() as after:
        w.session = after
        assert await w.drift() == []
        slots = """
          SELECT count(DISTINCT slot) FROM ledger_account_days WHERE company_id = :c AND account_number = '5010' AND entry_date = '2026-08-01'
        """
        assert await scalar(after, slots, c=w.company_id) == 2
    finally:
      await db.dispose()

  async def test_compaction_folds_the_slots_into_one_row_per_key_without_changing_a_sum(self, session: AsyncSession) -> None:
    w = await world(session)
    slotted = """
      SELECT (SELECT count(*) FROM ledger_account_days WHERE company_id = :c AND slot <> 0)
           + (SELECT count(*) FROM ledger_dimension_days WHERE company_id = :c AND slot <> 0)
    """
    assert await scalar(session, slotted, c=w.company_id) > 0
    async with w.as_owner():
      before = await reader_outputs(w)
    await ledger_account_days.compact_ledger_account_days(session, w.company_id)
    assert await scalar(session, slotted, c=w.company_id) == 0
    assert await w.drift() == []
    async with w.as_owner():
      assert await reader_outputs(w) == before


class TestReadersEqualTheirLineLevelPaths:
  async def test_trial_balance_kpi_and_dimension_pnl_read_the_same_numbers_from_the_summaries_as_from_the_lines(self, session: AsyncSession) -> None:
    w = await world(session)
    async with w.as_owner():
      summary = await reader_outputs(w)
    async with w.as_owner(raw=True):
      raw = await reader_outputs(w)
    assert len(summary) == 316
    assert summary == raw

    def full_year(mode: str) -> dict[str, tuple[Decimal, Decimal]]:
      return {r["account_number"]: (r["debit"], r["credit"]) for r in summary[tb_key("2026", mode, None, None, w.ib_id, None)]}

    # The fixture is not trivially empty: the year has activity on every path.
    assert len(full_year("exclude-all-year-end")) > 5
    assert summary["dimpnl 2026 1 None-None"] != []
    # Both paths leave the resultatavslut by shape (voucher 6, it zeroes 3001) out of 'exclude-all-year-end' and keep it in
    # 'include'; the 8990 omföring stays.
    assert full_year("exclude-all-year-end")["3001"] == (Decimal("0.5"), Decimal("1000.5"))
    assert full_year("include")["3001"] == (Decimal("1000.5"), Decimal("1000.5"))
    assert full_year("exclude-all-year-end")["8990"] == (40, 0)

  async def test_subtracts_an_excluded_entry_once_even_when_the_id_is_passed_twice(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    w = await world(session)
    voucher_3 = await scalar(
      session, "SELECT id FROM journal_entries WHERE fiscal_period_id = :p AND voucher_number = 3 AND voucher_series = 'A'", p=w.period_id
    )

    async def read(times: int) -> tuple[Any, ...]:
      async def chain(*_: Any) -> list[str]:
        return [str(voucher_3)] * times

      monkeypatch.setattr(trial_balance_aggregates, "year_end_chain_entry_ids", chain)
      monkeypatch.setattr(closing, "year_end_chain_entry_ids", chain)
      left_out = voucher_3 if times > 1 else None
      scope = (session, w.company_id, w.period_id)
      whole = await get_trial_balance_aggregates(*scope, "exclude-all-year-end", None, None, left_out)
      tagged = await get_trial_balance_aggregates(*scope, "exclude-all-year-end", None, None, left_out, {"6": "P1"})
      kpi = await fetch_kpi_aggregates(*scope, None)
      return whole, tagged, kpi, await get_dimension_pnl_buckets(*scope, "6", None, None)

    once = await read(1)
    assert await read(2) == once
    whole, tagged, _, dimension = once
    assert {r["account_number"]: (r["debit"], r["credit"]) for r in whole}["1930"] == (5030, 100)
    # Voucher 3 is the only line on dimension 6: stored once, subtracted once.
    assert (tagged, dimension) == ([], [])

  async def test_latest_posted_vouchers_is_the_max_per_series_of_the_posted_window(self, session: AsyncSession) -> None:
    w = await world(session)
    await w.post("2026-02-01", 40, Line("5010", 1), Line("1930", 0, 1), series="B")
    async with w.as_owner():
      for start, end in ((None, "2026-12-31"), ("2026-03-01", "2026-06-30"), (None, "2026-01-31"), ("2026-11-01", "2026-11-30")):
        expected = await session.execute(
          text("""
            SELECT coalesce(nullif(voucher_series, ''), 'A') AS voucher_series, max(voucher_number) AS last_number
            FROM journal_entries
            WHERE company_id = :c AND fiscal_period_id = :p AND status IN ('posted', 'reversed') AND voucher_number > 0
              AND entry_date <= :end AND (CAST(:start AS date) IS NULL OR entry_date >= CAST(:start AS date))
            GROUP BY 1 ORDER BY 1
          """),
          {"c": w.company_id, "p": w.period_id, "start": as_date(start), "end": as_date(end)},
        )
        latest = await journal_register_rpc.latest_posted_vouchers(session, w.company_id, w.period_id, start, end)
        assert latest == [dict(row) for row in expected.mappings()]
        assert latest


async def pages_world(session: AsyncSession) -> World:
  """world() plus what paging has to get right: two series sharing a number on one day, a busy stretch, tags, no series."""
  w = await world(session)
  # Same day, same number, two series: their 1930 lines interleave by line id.
  for series in ("A", "B"):
    lines = (Line("1930", 10), Line("1930", 20, dimensions={"1": "KS01"}), Line("1930", 0, 5), Line("3001", 0, 25))
    await w.post("2026-08-10", 20, *lines, series=series)
  for i in range(24):
    bank = Line("1930", 100 + i, dimensions={"1": "KS01"} if i % 4 == 0 else {})
    sales = Line("3001", 0, 100 + i, dimensions={"1": "KS01"} if i % 2 == 0 else {})
    await w.post(f"2026-08-{11 + i // 3}", 30 + i, bank, sales)
  await w.post("2026-09-01", 60, Line("1930", 7), Line("3001", 0, 7), series=None)
  return w


PAGE_WINDOWS: list[tuple[str | None, str | None]] = [(None, None), ("2026-03-01", "2026-08-12"), ("2026-08-10", "2026-08-10")]
PAGE_FILTERS: list[Dims | None] = [None, {}, {"1": "KS01"}, {"1": " KS01 "}, {"6": "P1"}, {"1": "KS02", "6": "P1"}]


def scope_of(w: World, window: tuple[str | None, str | None], exclude: UUID | None) -> Row:
  start, end = (as_date(day) for day in window)
  return {
    "company_id": str(w.company_id),
    "fiscal_period_id": str(w.period_id),
    "from_date": start,
    "to_date": end,
    "exclude_entry_id": str(exclude) if exclude else None,
  }


async def reference_lines(w: World, window: tuple[str | None, str | None], exclude: UUID | None, dims: Dims | None) -> list[Row]:
  """The window's lines in report order, straight from the journal."""
  rows = await w.session.execute(
    text("""
      SELECT l.id::text AS line_id, l.account_number, l.debit_amount, l.credit_amount, l.dimensions, e.id::text AS journal_entry_id,
             e.entry_date::text AS entry_date, e.voucher_series, e.voucher_number, e.description, e.source_type
      FROM journal_entries e
      JOIN journal_entry_lines l ON l.journal_entry_id = e.id
      WHERE e.company_id = CAST(:company_id AS uuid) AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid) AND e.status IN ('posted', 'reversed')
        AND (CAST(:from_date AS date) IS NULL OR e.entry_date >= CAST(:from_date AS date))
        AND (CAST(:to_date AS date) IS NULL OR e.entry_date <= CAST(:to_date AS date))
        AND (CAST(:exclude_entry_id AS uuid) IS NULL OR e.id <> CAST(:exclude_entry_id AS uuid))
        AND (CAST(:dimensions AS jsonb) IS NULL OR l.dimensions @> CAST(:dimensions AS jsonb))
      ORDER BY l.account_number, e.entry_date, e.voucher_number, l.id
    """),
    {**scope_of(w, window, exclude), "dimensions": None if dims is None else json.dumps(dims)},
  )
  return [dict(row) for row in rows.mappings()]


def position(line: Mapping[str, Any]) -> tuple[str, int, str]:
  """Where a line stands in report order: date, voucher number, line id."""
  return line["entry_date"], line["voucher_number"], line["line_id"]


async def read_pages(
  w: World, account: str, window: tuple[str | None, str | None], exclude: UUID | None, dims: Dims | None, limit: int
) -> list[dict[str, Any]]:
  """Every page of one account, each from the last line of the one before."""
  pages: list[dict[str, Any]] = []
  after = None
  for _ in range(100):
    page = await general_ledger.get_general_ledger_account_page(
      w.session,
      w.company_id,
      w.period_id,
      account,
      limit=limit,
      from_date=window[0],
      to_date=window[1],
      exclude_entry_id=exclude,
      dimensions=dims,
      after=after,
    )
    pages.append(page)
    if len(page["lines"]) < limit:
      return pages
    after = position(page["lines"][-1])
  raise AssertionError("the pages never ended")


class TestHuvudbokAndGrundbokPages:
  @pytest.mark.parametrize("raw", [False, True])
  async def test_pages_through_each_account_to_the_end_in_report_order_with_the_movement_before_each_page(self, session: AsyncSession, raw: bool) -> None:
    w = await pages_world(session)
    async with w.as_owner(raw=raw):
      for exclude, dims in product((None, w.ib_id), PAGE_FILTERS):
        period = await reference_lines(w, (None, None), exclude, dims)
        for window in PAGE_WINDOWS:
          reference = await reference_lines(w, window, exclude, dims)
          for account, limit in product(("1930", "3001", "5010", "9999"), (1, 4, 500)):
            label = (account, window, exclude, dims, limit)
            pages = await read_pages(w, account, window, exclude, dims, limit)
            assert [line for page in pages for line in page["lines"]] == [x for x in reference if x["account_number"] == account], label
            # Before a page: every period line before its first line, the window's start included (up to the cursor, or before `from`).
            cursors = [None, *(position(page["lines"][-1]) for page, _ in pairwise(pages))]
            for page, cursor in zip(pages, cursors, strict=True):
              moved = [x for x in period if x["account_number"] == account]
              before = [x for x in moved if (position(x) <= cursor if cursor else window[0] is not None and x["entry_date"] < window[0])]
              assert page["before_debit"] == sum(x["debit_amount"] for x in before), label
              assert page["before_credit"] == sum(x["credit_amount"] for x in before), label
      # Not vacuous: the busy account spans many pages, through both series on 2026-08-10.
      assert len(await read_pages(w, "1930", (None, None), w.ib_id, None, 4)) > 8

  async def test_line_counts_and_the_line_export_equal_their_line_level_paths(self, session: AsyncSession) -> None:
    w = await pages_world(session)
    account_ranges = [(None, None), ("1930", "1930"), ("1500", "3001"), ("3001", None), (None, "1930")]
    for raw in (False, True):
      async with w.as_owner(raw=raw):
        for window, exclude, dims in product(PAGE_WINDOWS, (None, w.ib_id), PAGE_FILTERS):
          label = (raw, window, exclude, dims)
          scope = scope_of(w, window, exclude)
          reference = await reference_lines(w, window, exclude, dims)
          accounts = [x["account_number"] for x in reference]
          assert await general_ledger._ledger_line_counts(session, scope, dims) == {n: accounts.count(n) for n in accounts}, label
          for low, high in account_ranges:
            exported = [general_ledger._page_line({**x, "line_id": None}) for x in await general_ledger._ledger_lines(session, scope, dims, low, high)]
            expected = [{**x, "line_id": "None"} for x in reference if (low or "") <= x["account_number"] <= (high or "9999")]
            assert exported == expected, (label, low, high)

  async def test_pages_the_grundbok_in_registration_order_a_missing_series_read_as_a(self, session: AsyncSession) -> None:
    w = await pages_world(session)
    ids = {"c": w.company_id, "p": w.period_id}
    async with w.as_owner():
      reference = await session.execute(
        text("""
          SELECT id::text AS id, coalesce(nullif(voucher_series, ''), 'A') AS voucher_series, voucher_number
          FROM journal_entries
          WHERE company_id = :c AND fiscal_period_id = :p AND status IN ('posted', 'reversed')
          ORDER BY coalesce(nullif(voucher_series, ''), 'A'), voucher_number, id
        """),
        ids,
      )
      expected = [dict(row) for row in reference.mappings()]
      assert ("A", 60) in [(e["voucher_series"], e["voucher_number"]) for e in expected]
      for limit in (1, 3, 500):
        seen: list[Row] = []
        for _ in range(100):
          page = await journal_register_rpc.get_journal_register_page(session, w.company_id, w.period_id, after=seen[-1] if seen else None, limit=limit)
          seen += page
          if len(page) < limit:
            break
        assert [{key: e[key] for key in ("id", "voucher_series", "voucher_number")} for e in seen] == expected, limit
        [sale] = [e for e in seen if (e["voucher_series"], e["voucher_number"]) == ("A", 2)]
        assert [line["account_number"] for line in sale["lines"]] == ["1510", "2611", "3001", "3001"]

      sums = await session.execute(
        text("""
          SELECT count(DISTINCT e.id) AS total_entries, sum(l.debit_amount) AS total_debit, sum(l.credit_amount) AS total_credit
          FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
          WHERE e.company_id = :c AND e.fiscal_period_id = :p AND e.status IN ('posted', 'reversed')
        """),
        ids,
      )
      assert await journal_register_rpc.get_journal_register_totals(session, w.company_id, w.period_id) == dict(sums.mappings().one())


async def test_lets_a_member_read_the_own_company_and_no_other(session: AsyncSession) -> None:
  w, other = await world(session), await seed_company(session)
  await ledger_tagset_days.build_ledger_tagset_days(session, w.company_id)
  summaries: tuple[Any, ...] = (
    LedgerAccountDay,
    LedgerAccountDaysCompany,
    LedgerAccountEntry,
    LedgerDimensionDay,
    LedgerTagsetDay,
    LedgerTagsetDaysCompany,
  )
  scope = scope_of(w, (None, None), None)

  async def readable() -> list[bool]:
    rows = [(await session.execute(select(model.company_id).where(model.company_id == w.company_id).limit(1))).all() for model in summaries]
    sums = await get_trial_balance_aggregates(session, w.company_id, w.period_id, "include")
    kpi = await fetch_kpi_aggregates(session, w.company_id, w.period_id, None)
    counts = await general_ledger._ledger_line_counts(session, scope, None)
    page = await general_ledger.get_general_ledger_account_page(session, w.company_id, w.period_id, "1930", limit=5)
    return [bool(read) for read in (*rows, sums, kpi["tb"], counts, page["lines"])]

  async with company_scope(session, other.user_id, other.company_id):
    assert await readable() == [False] * 10
    for model in summaries:
      removed = await session.execute(delete(model).where(model.company_id == w.company_id).execution_options(synchronize_session=False))
      assert isinstance(removed, CursorResult)
      assert removed.rowcount == 0
  async with company_scope(session, w.seeded.user_id, w.company_id):
    assert await readable() == [True] * 10
  assert await w.drift() == []
