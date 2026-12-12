"""Port of tests/pg/dimension-cross.pg.test.ts (20261101121500_dimension_cross_report, accounted#133).

ledger_tagset_days holds the posted ledger's sums per account, day and the line's whole tag set, kept in step by the
kept SQL ledger_days_apply_lines and built per company by build_ledger_tagset_days; get_dimension_cross_buckets reads
two dimensions of the same line from it (or from the lines until the company is built) and get_dimension_cross_lines
pages the lines behind one cell.

  1. every write path leaves ledger_tagset_days equal to the journal (ledger_tagset_days_drift is empty): posting,
     storno, inline rättelse, a date change, a dimension retag, delete_last_voucher
  2. a company is read from the rows only after its build; the build and a rebuild leave no drift; compaction folds
     the slots, sums unchanged
  3. the buckets are the same on all three paths (rows, locator, lines), leave out what get_dimension_pnl_buckets
     leaves out (the IB entry, the year-end chain, other periods, balance accounts), and summed over one axis are
     get_dimension_pnl_buckets
  4. the lines of a cell, paged to the end, are exactly the lines its bucket sums, with the codes trimmed as
     JavaScript trims them and NULL the untagged row or column
  5. another company's member reads nothing

The two drift cases and the refusal run. The cases that build a company need_stub: build_ledger_tagset_days and its
cron helpers are reports' (api.reports.ledger_tagset_days). The three report RPCs (api.dimensions.cross_report) are
ported; they read closing's year_end_chain_entry_ids, a stub here, which owner_fakes stands in for with the SQL's
year-end chain. Until the build lands, TestTheLinePathsBeforeTheBuild runs cases 3-5 on the two paths a company takes
before its build (the ledger_dimension_entries locator and the lines). The owner reads run as the member under `as_user` with the TS's companies-table switch in a savepoint
that is rolled back (Fortknox has no database roles, PLAN 4.1 step 4). Case 5's reads run inside tenancy's
company_scope; its "no API role writes the rows or builds them" asserts (42501 on role grants) have no counterpart
without database roles and are dropped: only the kept SQL writes ledger_tagset_days.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.companies.scoping import company_scope
from api.dimensions.cross_report import get_dimension_cross_buckets, get_dimension_cross_lines, get_dimension_pnl_buckets
from api.dimensions.retag_service import retag_line_dimensions
from api.models.reports import LedgerTagsetDay
from api.reports.ledger_tagset_days import (
  build_ledger_tagset_days,
  compact_ledger_tagset_days,
  ledger_tagset_days_pending,
  ledger_tagset_days_ready,
  ledger_tagset_days_unfolded,
)
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_draft_journal_entry, insert_fiscal_period, insert_lines, post, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal

NEEDS_BUILD = pytest.mark.needs_stub("api.reports.ledger_tagset_days.build_ledger_tagset_days")

ACCOUNTS = ["1229", "1510", "1930", "2081", "2099", "2611", "3001", "3041", "5010", "5420", "7832"]


@dataclass(frozen=True, slots=True)
class L:
  account: str
  debit: D | int = 0
  credit: D | int = 0
  dims: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class World:
  user_id: UUID
  company_id: UUID
  period_id: UUID
  prior_period_id: UUID
  ib_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Posted:
  id: UUID
  line_ids: list[UUID]


async def ensure_accounts(session: AsyncSession, company_id: UUID, user_id: UUID, accounts: Sequence[str]) -> None:
  for account in accounts:
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, :a, 'Konto ' || :a, CAST(left(:a, 1) AS int),
                CASE WHEN :a < '2000' THEN 'asset' WHEN :a < '3000' THEN 'liability'
                     WHEN :a < '4000' THEN 'revenue' ELSE 'expense' END,
                CASE WHEN :a < '2000' OR :a >= '4000' THEN 'debit' ELSE 'credit' END)
        ON CONFLICT DO NOTHING
      """),
      {"u": user_id, "c": company_id, "a": account},
    )


async def post_entry(
  session: AsyncSession,
  w: World,
  *,
  on: str,
  lines: Sequence[L],
  voucher: int,
  source_type: str = "manual",
  period_id: UUID | None = None,
  reverses_id: UUID | None = None,
) -> Posted:
  """A draft with lines, then posted the way the fixtures post (draft -> posted UPDATE)."""
  seeded = _seeded(w)
  entry_id = await insert_draft_journal_entry(
    session, seeded, entry_date=date.fromisoformat(on), source_type=source_type, voucher_number=voucher, fiscal_period_id=period_id or w.period_id
  )
  if reverses_id is not None:
    await session.execute(text("UPDATE journal_entries SET reverses_id = :r WHERE id = :id"), {"id": entry_id, "r": reverses_id})
  await insert_lines(session, entry_id, [Line(x.account, debit_amount=x.debit, credit_amount=x.credit, dimensions=x.dims) for x in lines])
  line_ids = list(
    (await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"), {"id": entry_id})).scalars()
  )
  await post(session, entry_id)
  return Posted(entry_id, line_ids)


def _seeded(w: World) -> Seeded:
  return Seeded(w.user_id, w.company_id, w.period_id)


async def storno(session: AsyncSession, w: World, original: Posted, lines: Sequence[L], on: str, voucher: int, period_id: UUID | None = None) -> UUID:
  mirrored = [L(x.account, debit=x.credit, credit=x.debit, dims=x.dims) for x in lines]
  reversal = await post_entry(session, w, on=on, lines=mirrored, source_type="storno", voucher=voucher, period_id=period_id, reverses_id=original.id)
  await session.execute(
    text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :r WHERE id = :id"),
    {"id": original.id, "r": reversal.id},
  )
  return reversal.id


async def register_dimension_values(session: AsyncSession, company_id: UUID, values: Sequence[tuple[int, str]]) -> None:
  for sie_dim_no, code in values:
    dimension_id = (
      await session.execute(
        text("""
          INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, is_active)
          VALUES (:c, :n, :name, true, false, true)
          ON CONFLICT (company_id, sie_dim_no) DO UPDATE SET is_active = true
          RETURNING id
        """),
        {"c": company_id, "n": sie_dim_no, "name": f"Dim {sie_dim_no}"},
      )
    ).scalar_one()
    await session.execute(
      text("""
        INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active)
        VALUES (:c, :d, :code, :code, true)
        ON CONFLICT (company_id, dimension_id, code) DO UPDATE SET is_active = true
      """),
      {"c": company_id, "d": dimension_id, "code": code},
    )


async def drift(session: AsyncSession, company_id: UUID) -> list[Any]:
  return list((await session.execute(text("SELECT * FROM ledger_tagset_days_drift(:c)"), {"c": company_id})).all())


async def world(session: AsyncSession) -> World:
  """One aktiebolag, FY2026 with an IB verifikat (one tagged result line, to prove it stays out), lines tagged on
  dimensions 1 and 6 in every combination, a blank-padded code, a blank code, a tagged balance line, a year_end entry,
  the storno of last year's year_end entry, a reversed verifikat and its storno, and a tagged line in last year's
  period."""
  seeded = await seed_company(session)
  prior_period_id = await insert_fiscal_period(
    session, seeded.user_id, seeded.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31)
  )
  await ensure_accounts(session, seeded.company_id, seeded.user_id, ACCOUNTS)
  w = World(seeded.user_id, seeded.company_id, seeded.fiscal_period_id, prior_period_id)

  ib = await post_entry(
    session, w, on="2026-01-01", source_type="opening_balance", voucher=1, lines=[L("1930", debit=77), L("3001", credit=77, dims={"1": "KS01", "6": "P1"})]
  )
  w.ib_id = ib.id
  await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :id"), {"id": w.period_id, "e": ib.id})

  await post_entry(
    session,
    w,
    on="2026-03-10",
    voucher=2,
    lines=[
      L("1510", debit=1250),
      L("3001", credit=D("1000.5"), dims={"1": "KS01", "6": "P1"}),
      L("3001", debit=D("0.5"), dims={"1": " KS01 "}),
      L("2611", credit=250),
    ],
  )
  await post_entry(session, w, on="2026-04-02", voucher=3, lines=[L("5010", debit=800, dims={"1": "KS02", "6": "P1"}), L("1930", credit=800)])
  await post_entry(session, w, on="2026-05-05", voucher=4, lines=[L("5010", debit=300, dims={"6": "P2"}), L("1930", credit=300)])
  await post_entry(
    session,
    w,
    on="2026-05-20",
    voucher=5,
    lines=[
      L("5010", debit=50),
      # Blanks pass the bag CHECK (jel_dimensions_well_formed) but are no code: stored as a tag set, read by every
      # report as untagged.
      L("5420", debit=40, dims={"1": "  "}),
      L("1930", credit=90, dims={"1": "KS01"}),
    ],
  )
  reversed_lines = [L("5010", debit=200, dims={"1": "KS01", "6": "P2"}), L("1930", credit=200)]
  reversed_entry = await post_entry(session, w, on="2026-07-01", voucher=6, lines=reversed_lines)
  await storno(session, w, reversed_entry, reversed_lines, "2026-07-03", 7)
  await post_entry(
    session, w, on="2026-12-31", source_type="year_end", voucher=8, lines=[L("7832", debit=500, dims={"1": "KS01", "6": "P1"}), L("1229", credit=500)]
  )
  # Last year's year_end entry, reversed by a storno booked this year.
  ye2025_lines = [L("7832", debit=200, dims={"1": "KS01"}), L("1229", credit=200)]
  ye2025 = await post_entry(session, w, on="2025-12-31", source_type="year_end", voucher=1, period_id=prior_period_id, lines=ye2025_lines)
  await storno(session, w, ye2025, ye2025_lines, "2026-01-15", 9)
  await post_entry(
    session, w, on="2025-06-01", voucher=2, period_id=prior_period_id, lines=[L("1930", debit=100), L("3001", credit=100, dims={"1": "KS01", "6": "P1"})]
  )
  return w


Path = Literal["rows", "locator", "lines"]


@asynccontextmanager
async def as_owner(session: AsyncSession, w: World, path: Path) -> AsyncIterator[None]:
  """Run the block as the company's owner, reading the rows, or hiding them so the RPC takes a line path; rolled
  back after, as the TS's transaction was."""
  savepoint = await session.begin_nested()
  try:
    if path == "rows":
      await session.execute(text("INSERT INTO ledger_tagset_days_companies (company_id) VALUES (:c) ON CONFLICT DO NOTHING"), {"c": w.company_id})
    else:
      await session.execute(text("DELETE FROM ledger_tagset_days_companies WHERE company_id = :c"), {"c": w.company_id})
    if path == "lines":
      await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": w.company_id})
    async with as_user(session, w.user_id, w.company_id):
      yield
  finally:
    await savepoint.rollback()


def d(value: str | None) -> date | None:
  return None if value is None else date.fromisoformat(value)


async def buckets(
  session: AsyncSession, w: World, a: str, b: str, from_: str | None = None, to: str | None = None, period: UUID | None = None
) -> list[dict[str, Any]]:
  return await get_dimension_cross_buckets(session, w.company_id, period or w.period_id, a, b, d(from_), d(to))


RANGES: list[tuple[str | None, str | None]] = [
  (None, None),
  ("2026-03-01", "2026-06-30"),
  ("2026-01-01", "2026-03-31"),
  ("2026-12-31", "2026-12-31"),
  ("2026-07-01", "2026-07-02"),
]


async def all_buckets(session: AsyncSession, w: World) -> dict[str, list[dict[str, Any]]]:
  out: dict[str, list[dict[str, Any]]] = {}
  for period in (w.period_id, w.prior_period_id):
    for a, b in (("1", "6"), ("6", "1"), ("1", "9"), ("9", "6")):
      for from_, to in RANGES:
        out[f"{period} {a}x{b} {from_}-{to}"] = await buckets(session, w, a, b, from_, to, period)
  return out


async def cell_lines(
  session: AsyncSession,
  w: World,
  a: str,
  code_a: str | None,
  b: str,
  code_b: str | None,
  *,
  from_: str | None = None,
  to: str | None = None,
  account_from: str | None = None,
  account_to: str | None = None,
  limit: int = 200,
) -> tuple[list[dict[str, Any]], int]:
  """Every line of a cell, read page by page."""
  lines: list[dict[str, Any]] = []
  after: dict[str, Any] | None = None
  pages = 0
  while True:
    page = await get_dimension_cross_lines(
      session,
      w.company_id,
      w.period_id,
      a,
      code_a,
      b,
      code_b,
      account_from,
      account_to,
      d(from_),
      d(to),
      d(after["entry_date"]) if after else None,
      after["voucher_number"] if after else None,
      after["line_id"] if after else None,
      limit,
    )
    pages += 1
    lines.extend(page["lines"])
    if not page["has_more"]:
      break
    after = page["lines"][-1]
    if pages > 50:
      raise AssertionError("paging does not end")
  return lines, pages


def sorted_buckets(rows: list[dict[str, Any]]) -> list[str]:
  """Order-free comparison: the RPC orders by the database's collation."""
  return sorted(f"{r['account_number']}|{r['code_a']}|{r['code_b']}|{D(str(r['debit'])).normalize()}|{D(str(r['credit'])).normalize()}" for r in rows)


def trimmed(value: Any) -> str | None:
  """JavaScript's trim: the Unicode white space and line terminators, no-break space included."""
  if not isinstance(value, str):
    return None
  stripped = value.strip(" \t\n\v\f\r                 　﻿")
  return stripped or None


class TestLedgerTagsetDaysKeptEqualToTheJournal:
  async def test_holds_every_tagged_line_by_its_whole_tag_set_and_nothing_else(self, session: AsyncSession) -> None:
    w = await world(session)
    assert await drift(session, w.company_id) == []
    rows = (
      await session.execute(
        text("""
          SELECT account_number, tags, CAST(sum(line_count) AS int) AS n FROM ledger_tagset_days
           WHERE company_id = :c AND fiscal_period_id = :p AND entry_date = '2026-05-20'
           GROUP BY 1, 2 ORDER BY 1
        """),
        {"c": w.company_id, "p": w.period_id},
      )
    ).all()
    # The untagged 5010 line has no row; the blank 5420 code is a stored tag set.
    assert [(r.account_number, r.tags, r.n) for r in rows] == [("1930", {"1": "KS01"}, 1), ("5420", {"1": "  "}, 1)]

  async def test_stays_equal_through_storno_inline_rattelse_a_date_change_a_retag_and_delete_last_voucher(self, session: AsyncSession) -> None:
    w = await world(session)
    lines = [L("5010", debit=300, dims={"1": "KS02", "6": "P3"}), L("1930", credit=300)]
    entry = await post_entry(session, w, on="2026-06-01", voucher=20, lines=lines)
    assert await drift(session, w.company_id) == []

    await storno(session, w, entry, lines, "2026-06-03", 21)
    assert await drift(session, w.company_id) == []

    target = await post_entry(session, w, on="2026-07-10", voucher=22, lines=[L("5010", debit=1000, dims={"6": "P1"}), L("1930", credit=1000)])
    await engine.correct_entry_lines_inline(
      session,
      w.company_id,
      str(target.id),
      [str(target.line_ids[0])],
      [{"account_number": "5420", "debit_amount": 1000, "credit_amount": 0, "line_description": "Programvara"}],
      w.user_id,
    )
    assert await drift(session, w.company_id) == []

    await engine.correct_entry_metadata(session, w.company_id, str(target.id), None, "2026-07-20", w.user_id)
    assert await drift(session, w.company_id) == []

    line_id = (
      await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '5420'"), {"e": target.id})
    ).scalar_one()
    await register_dimension_values(session, w.company_id, [(1, "KS01"), (6, "P2")])
    async with session.begin_nested():
      await retag_line_dimensions(session, w.company_id, line_id, {"1": "KS01", "6": "P2"}, "Fel projekt", w.user_id)
    assert await drift(session, w.company_id) == []

    last = await post_entry(session, w, on="2026-09-01", voucher=23, lines=[L("5010", debit=400, dims={"1": "KS01"}), L("1930", credit=400)])
    await session.execute(
      text("""
        INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number)
        VALUES (:u, :c, :p, 'A', 23)
        ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = 23
      """),
      {"u": w.user_id, "c": w.company_id, "p": w.period_id},
    )
    async with as_user(session, w.user_id, w.company_id):
      result = await engine.delete_last_voucher(session, w.company_id, str(last.id))
      assert result["deleted"] is True
    assert await drift(session, w.company_id) == []

  @NEEDS_BUILD
  async def test_reads_a_company_from_its_rows_only_after_the_build_build_rebuild_and_compaction_change_no_sum(self, session: AsyncSession) -> None:
    w = await world(session)
    # Not listed until built, and the cron finds it.
    assert await ledger_tagset_days_ready(session, w.company_id) is False
    assert w.company_id in await ledger_tagset_days_pending(session, 100000)

    # A company whose rows were lost is rebuilt from its journal.
    await session.execute(text("DELETE FROM ledger_tagset_days WHERE company_id = :c"), {"c": w.company_id})
    assert len(await drift(session, w.company_id)) > 0
    await build_ledger_tagset_days(session, w.company_id)
    assert await ledger_tagset_days_ready(session, w.company_id) is True
    assert await drift(session, w.company_id) == []
    async with as_owner(session, w, "rows"):
      before = await all_buckets(session, w)
    await build_ledger_tagset_days(session, w.company_id)
    assert await drift(session, w.company_id) == []

    # Writers add to their own slot; compaction folds them into slot 0.
    await post_entry(session, w, on="2026-03-10", voucher=30, lines=[L("3001", credit=10, dims={"1": "KS01", "6": "P1"}), L("1930", debit=10)])
    assert w.company_id in await ledger_tagset_days_unfolded(session, 100000)
    async with as_owner(session, w, "rows"):
      with_post = await all_buckets(session, w)
    assert with_post != before
    await compact_ledger_tagset_days(session, w.company_id)
    slots = (await session.execute(text("SELECT count(*) FROM ledger_tagset_days WHERE company_id = :c AND slot <> 0"), {"c": w.company_id})).scalar_one()
    assert slots == 0
    assert await drift(session, w.company_id) == []
    async with as_owner(session, w, "rows"):
      assert await all_buckets(session, w) == with_post


class TestGetDimensionCrossBuckets:
  @NEEDS_BUILD
  async def test_answers_the_same_on_the_rows_the_locator_and_the_lines(self, session: AsyncSession) -> None:
    w = await world(session)
    await build_ledger_tagset_days(session, w.company_id)
    async with as_owner(session, w, "rows"):
      rows = await all_buckets(session, w)
    async with as_owner(session, w, "locator"):
      located = await all_buckets(session, w)
    async with as_owner(session, w, "lines"):
      lines = await all_buckets(session, w)
    assert len(rows) == 40
    assert rows == located
    assert rows == lines

  @NEEDS_BUILD
  async def test_is_the_tagged_result_lines_of_the_period_the_ib_entry_the_year_end_chain_and_balance_lines_left_out(self, session: AsyncSession) -> None:
    w = await world(session)
    await build_ledger_tagset_days(session, w.company_id)
    async with as_owner(session, w, "rows"):
      full = await buckets(session, w, "1", "6")
    assert sorted_buckets(full) == sorted_buckets(
      [
        {"account_number": "3001", "code_a": " KS01 ", "code_b": None, "debit": "0.5", "credit": "0"},
        {"account_number": "3001", "code_a": "KS01", "code_b": "P1", "debit": "0", "credit": "1000.5"},
        {"account_number": "5010", "code_a": "KS01", "code_b": "P2", "debit": "200", "credit": "200"},
        {"account_number": "5010", "code_a": "KS02", "code_b": "P1", "debit": "800", "credit": "0"},
        {"account_number": "5010", "code_a": None, "code_b": "P2", "debit": "300", "credit": "0"},
        # As stored: the report trims it away and counts it in the remainder.
        {"account_number": "5420", "code_a": "  ", "code_b": None, "debit": "40", "credit": "0"},
      ]
    )
    # Swapping the axes swaps the codes, nothing else.
    async with as_owner(session, w, "rows"):
      swapped = await buckets(session, w, "6", "1")
    transposed = [{**r, "code_a": r["code_b"], "code_b": r["code_a"]} for r in full]
    assert sorted_buckets(swapped) == sorted_buckets(transposed)
    # Last year's tagged line is in last year only.
    async with as_owner(session, w, "rows"):
      prior = await buckets(session, w, "1", "6", None, None, w.prior_period_id)
    assert sorted_buckets(prior) == sorted_buckets([{"account_number": "3001", "code_a": "KS01", "code_b": "P1", "debit": "0", "credit": "100"}])

  @NEEDS_BUILD
  async def test_summed_over_the_other_axis_is_get_dimension_pnl_buckets_for_every_result_account(self, session: AsyncSession) -> None:
    w = await world(session)
    await build_ledger_tagset_days(session, w.company_id)
    async with as_owner(session, w, "rows"):
      for from_, to in RANGES:
        for a, b in (("1", "6"), ("6", "1")):
          cross = await buckets(session, w, a, b, from_, to)
          summed: dict[str, tuple[D, D]] = {}
          for r in cross:
            if r["code_a"] is None:
              continue
            key = f"{r['account_number']}|{r['code_a']}"
            debit, credit = summed.get(key, (D(0), D(0)))
            summed[key] = (debit + D(str(r["debit"])), credit + D(str(r["credit"])))
          pnl_rows = await get_dimension_pnl_buckets(session, w.company_id, w.period_id, a, d(from_), d(to))
          pnl = {f"{r['account_number']}|{r['code']}": (D(str(r["debit"])), D(str(r["credit"]))) for r in pnl_rows if "3000" <= r["account_number"] < "9000"}
          assert summed == pnl, f"{a}x{b} {from_}-{to}"

  async def test_refuses_one_dimension_on_both_axes(self, session: AsyncSession) -> None:
    w = await world(session)
    async with as_owner(session, w, "rows"):
      with pytest.raises(Exception) as raised:
        await buckets(session, w, "1", "1")
    assert getattr(raised.value, "sqlstate", None) == "22023"


class TestGetDimensionCrossLines:
  @NEEDS_BUILD
  async def test_pages_each_cell_to_its_end_and_the_lines_sum_to_its_bucket_on_every_path(self, session: AsyncSession) -> None:
    w = await world(session)
    # A busy cell, so paging has something to do: eight verifikat of KS03 x P3 on three days.
    for i in range(7):
      await post_entry(
        session,
        w,
        on="2026-08-10" if i < 4 else "2026-08-11",
        voucher=40 + i,
        lines=[L("3041", credit=10 + i, dims={"1": "KS03", "6": "P3"}), L("1930", debit=10 + i)],
      )
    # A code padded with a no-break space, as an import can leave it: the report merges it into KS03 (JavaScript
    # trim), so the cell's lines must too.
    await post_entry(session, w, on="2026-08-12", voucher=47, lines=[L("3041", credit=5, dims={"1": "KS03 ", "6": "P3"}), L("1930", debit=5)])
    await build_ledger_tagset_days(session, w.company_id)
    for path in ("rows", "lines"):
      async with as_owner(session, w, path):
        everything = await buckets(session, w, "1", "6")
        # The report's cells: codes trimmed, the untagged row and column NULL.
        cells: dict[str, dict[str, Any]] = {}
        for r in everything:
          a = trimmed(r["code_a"])
          b = trimmed(r["code_b"])
          # Neither code after trimming: the generator's remainder, not a cell of its own.
          if a is None and b is None:
            continue
          cell = cells.setdefault(f"{a}|{b}", {"a": a, "b": b, "debit": D(0), "credit": D(0)})
          cell["debit"] += D(str(r["debit"]))
          cell["credit"] += D(str(r["credit"]))
        assert len(cells) == 6
        for cell in cells.values():
          lines, pages = await cell_lines(session, w, "1", cell["a"], "6", cell["b"], limit=3)
          assert sum(D(str(x["debit_amount"])) for x in lines) == cell["debit"], f"{path} {cell['a']}x{cell['b']}"
          assert sum(D(str(x["credit_amount"])) for x in lines) == cell["credit"], f"{path} {cell['a']}x{cell['b']}"
          # In report order, no line twice.
          order = [f"{x['entry_date']}|{str(x['voucher_number']).rjust(6, '0')}|{x['line_id']}" for x in lines]
          assert order == sorted(order)
          assert len({x["line_id"] for x in lines}) == len(lines)
          assert pages == max(1, -(-len(lines) // 3))
        busy, busy_pages = await cell_lines(session, w, "1", "KS03", "6", "P3", limit=3)
        assert len(busy) == 8
        assert busy_pages == 3

  @NEEDS_BUILD
  async def test_reads_the_untagged_cell_as_the_result_lines_with_neither_tag_blank_codes_included(self, session: AsyncSession) -> None:
    w = await world(session)
    await build_ledger_tagset_days(session, w.company_id)
    async with as_owner(session, w, "rows"):
      lines, _ = await cell_lines(session, w, "1", None, "6", None)
      assert sorted((x["account_number"], D(str(x["debit_amount"])), D(str(x["credit_amount"]))) for x in lines) == [
        ("5010", D(50), D(0)),
        ("5420", D(40), D(0)),
      ]
      # A blank-padded code is its trimmed value; an account range narrows.
      padded, _ = await cell_lines(session, w, "1", "KS01", "6", None)
      assert [(x["account_number"], D(str(x["debit_amount"]))) for x in padded] == [("3001", D("0.5"))]
      costs, _ = await cell_lines(session, w, "1", "KS01", "6", "P2", account_from="4000", account_to="7999")
      assert len(costs) == 2
      revenue, _ = await cell_lines(session, w, "1", "KS01", "6", "P2", account_from="3000", account_to="3999")
      assert len(revenue) == 0
      # The window and the exclusions hold here too: no IB line, no year_end line.
      q1, _ = await cell_lines(session, w, "1", "KS01", "6", "P1", from_="2026-01-01", to="2026-03-31")
      assert [D(str(x["credit_amount"])) for x in q1] == [D("1000.5")]
      dec, _ = await cell_lines(session, w, "1", "KS01", "6", "P1", from_="2026-12-01", to="2026-12-31")
      assert dec == []


class TestDimensionCrossApiRoles:
  @NEEDS_BUILD
  async def test_another_companys_member_reads_nothing(self, session: AsyncSession) -> None:
    w = await world(session)
    await build_ledger_tagset_days(session, w.company_id)
    stranger = await seed_company(session)
    async with as_user(session, stranger.user_id, stranger.company_id):
      assert await get_dimension_cross_buckets(session, w.company_id, w.period_id, "1", "6", None, None) == []
      page = await get_dimension_cross_lines(session, w.company_id, w.period_id, "1", "KS01", "6", "P1", None, None, None, None, None, None, None, 50)
      assert page["lines"] == []
    async with company_scope(session, stranger.user_id, stranger.company_id):
      assert (await session.execute(select(LedgerTagsetDay.id).where(LedgerTagsetDay.company_id == w.company_id))).all() == []
    async with company_scope(session, w.user_id, w.company_id):
      assert len((await session.execute(select(LedgerTagsetDay.id).where(LedgerTagsetDay.company_id == w.company_id))).all()) > 0


EXPECTED_1X6 = [
  {"account_number": "3001", "code_a": " KS01 ", "code_b": None, "debit": "0.5", "credit": "0"},
  {"account_number": "3001", "code_a": "KS01", "code_b": "P1", "debit": "0", "credit": "1000.5"},
  {"account_number": "5010", "code_a": "KS01", "code_b": "P2", "debit": "200", "credit": "200"},
  {"account_number": "5010", "code_a": "KS02", "code_b": "P1", "debit": "800", "credit": "0"},
  {"account_number": "5010", "code_a": None, "code_b": "P2", "debit": "300", "credit": "0"},
  {"account_number": "5420", "code_a": "  ", "code_b": None, "debit": "40", "credit": "0"},
]

LINE_PATHS: list[Path] = ["locator", "lines"]


class TestTheLinePathsBeforeTheBuild:
  """Cases 3-5 on the paths a company is read from before build_ledger_tagset_days lists it."""

  async def test_the_locator_and_the_lines_answer_the_same(self, session: AsyncSession) -> None:
    w = await world(session)
    async with as_owner(session, w, "locator"):
      located = await all_buckets(session, w)
    async with as_owner(session, w, "lines"):
      lines = await all_buckets(session, w)
    assert len(located) == 40
    assert located == lines
    assert any(located.values())

  @pytest.mark.parametrize("path", LINE_PATHS)
  async def test_is_the_tagged_result_lines_of_the_period_without_the_ib_entry_the_year_end_chain_and_balance_lines(
    self, session: AsyncSession, path: Path
  ) -> None:
    w = await world(session)
    async with as_owner(session, w, path):
      full = await buckets(session, w, "1", "6")
      swapped = await buckets(session, w, "6", "1")
      prior = await buckets(session, w, "1", "6", None, None, w.prior_period_id)
    assert sorted_buckets(full) == sorted_buckets(EXPECTED_1X6)
    assert sorted_buckets(swapped) == sorted_buckets([{**r, "code_a": r["code_b"], "code_b": r["code_a"]} for r in full])
    assert sorted_buckets(prior) == sorted_buckets([{"account_number": "3001", "code_a": "KS01", "code_b": "P1", "debit": "0", "credit": "100"}])
    assert all(isinstance(r["debit"], Decimal) and isinstance(r["credit"], Decimal) for r in full)

  @pytest.mark.parametrize("path", LINE_PATHS)
  async def test_summed_over_the_other_axis_is_get_dimension_pnl_buckets(self, session: AsyncSession, path: Path) -> None:
    w = await world(session)
    async with as_owner(session, w, path):
      for from_, to in RANGES:
        for a, b in (("1", "6"), ("6", "1")):
          summed: dict[str, tuple[D, D]] = {}
          for r in await buckets(session, w, a, b, from_, to):
            if r["code_a"] is None:
              continue
            key = f"{r['account_number']}|{r['code_a']}"
            debit, credit = summed.get(key, (D(0), D(0)))
            summed[key] = (debit + r["debit"], credit + r["credit"])
          pnl_rows = await get_dimension_pnl_buckets(session, w.company_id, w.period_id, a, d(from_), d(to))
          pnl = {f"{r['account_number']}|{r['code']}": (r["debit"], r["credit"]) for r in pnl_rows if "3000" <= r["account_number"] < "9000"}
          assert summed == pnl, f"{path} {a}x{b} {from_}-{to}"

  @pytest.mark.parametrize("path", LINE_PATHS)
  async def test_get_dimension_pnl_buckets_keeps_balance_accounts_and_leaves_out_the_ib_entry_and_the_year_end_chain(
    self, session: AsyncSession, path: Path
  ) -> None:
    w = await world(session)
    async with as_owner(session, w, path):
      rows = await get_dimension_pnl_buckets(session, w.company_id, w.period_id, "1", None, None)
    assert sorted((r["account_number"], r["code"], r["debit"], r["credit"]) for r in rows) == [
      ("1930", "KS01", D(0), D(90)),
      ("3001", " KS01 ", D("0.5"), D(0)),
      ("3001", "KS01", D(0), D("1000.5")),
      ("5010", "KS01", D(200), D(200)),
      ("5010", "KS02", D(800), D(0)),
      ("5420", "  ", D(40), D(0)),
    ]

  @pytest.mark.parametrize("path", LINE_PATHS)
  async def test_pages_each_cell_to_its_end_and_the_lines_sum_to_its_bucket(self, session: AsyncSession, path: Path) -> None:
    w = await world(session)
    for i in range(7):
      await post_entry(
        session,
        w,
        on="2026-08-10" if i < 4 else "2026-08-11",
        voucher=40 + i,
        lines=[L("3041", credit=10 + i, dims={"1": "KS03", "6": "P3"}), L("1930", debit=10 + i)],
      )
    await post_entry(session, w, on="2026-08-12", voucher=47, lines=[L("3041", credit=5, dims={"1": "KS03 ", "6": "P3"}), L("1930", debit=5)])
    async with as_owner(session, w, path):
      cells: dict[str, dict[str, Any]] = {}
      for r in await buckets(session, w, "1", "6"):
        a, b = trimmed(r["code_a"]), trimmed(r["code_b"])
        if a is None and b is None:
          continue
        cell = cells.setdefault(f"{a}|{b}", {"a": a, "b": b, "debit": D(0), "credit": D(0)})
        cell["debit"] += r["debit"]
        cell["credit"] += r["credit"]
      assert len(cells) == 6
      for cell in cells.values():
        lines, pages = await cell_lines(session, w, "1", cell["a"], "6", cell["b"], limit=3)
        assert sum(D(str(x["debit_amount"])) for x in lines) == cell["debit"], f"{cell['a']}x{cell['b']}"
        assert sum(D(str(x["credit_amount"])) for x in lines) == cell["credit"], f"{cell['a']}x{cell['b']}"
        order = [f"{x['entry_date']}|{str(x['voucher_number']).rjust(6, '0')}|{x['line_id']}" for x in lines]
        assert order == sorted(order)
        assert len({x["line_id"] for x in lines}) == len(lines)
        assert pages == max(1, -(-len(lines) // 3))
      busy, busy_pages = await cell_lines(session, w, "1", "KS03", "6", "P3", limit=3)
      assert len(busy) == 8
      assert busy_pages == 3

  @pytest.mark.parametrize("path", LINE_PATHS)
  async def test_reads_the_untagged_cell_as_the_result_lines_with_neither_tag_blank_codes_included(self, session: AsyncSession, path: Path) -> None:
    w = await world(session)
    async with as_owner(session, w, path):
      lines, _ = await cell_lines(session, w, "1", None, "6", None)
      assert sorted((x["account_number"], D(str(x["debit_amount"])), D(str(x["credit_amount"]))) for x in lines) == [
        ("5010", D(50), D(0)),
        ("5420", D(40), D(0)),
      ]
      padded, _ = await cell_lines(session, w, "1", "KS01", "6", None)
      assert [(x["account_number"], D(str(x["debit_amount"]))) for x in padded] == [("3001", D("0.5"))]
      # The requested codes are trimmed the same way (dimension_code_trim), a blank one is the untagged row.
      asked_padded, _ = await cell_lines(session, w, "1", " KS01 ", "6", " ")
      assert asked_padded == padded
      costs, _ = await cell_lines(session, w, "1", "KS01", "6", "P2", account_from="4000", account_to="7999")
      assert len(costs) == 2
      revenue, _ = await cell_lines(session, w, "1", "KS01", "6", "P2", account_from="3000", account_to="3999")
      assert len(revenue) == 0
      q1, _ = await cell_lines(session, w, "1", "KS01", "6", "P1", from_="2026-01-01", to="2026-03-31")
      assert [D(str(x["credit_amount"])) for x in q1] == [D("1000.5")]
      dec, _ = await cell_lines(session, w, "1", "KS01", "6", "P1", from_="2026-12-01", to="2026-12-31")
      assert dec == []

  async def test_refuses_one_dimension_on_both_axes_for_the_lines_too(self, session: AsyncSession) -> None:
    w = await world(session)
    with pytest.raises(Exception) as raised:
      await get_dimension_cross_lines(session, w.company_id, w.period_id, "1", "KS01", "1", None, None, None, None, None, None, None, None, 10)
    assert getattr(raised.value, "sqlstate", None) == "22023"

  async def test_another_companys_member_reads_nothing(self, session: AsyncSession) -> None:
    w = await world(session)
    stranger = await seed_company(session)
    async with as_user(session, stranger.user_id, stranger.company_id):
      assert await get_dimension_cross_buckets(session, w.company_id, w.period_id, "1", "6", None, None) == []
      assert await get_dimension_pnl_buckets(session, w.company_id, w.period_id, "1", None, None) == []
      page = await get_dimension_cross_lines(session, w.company_id, w.period_id, "1", "KS01", "6", "P1", None, None, None, None, None, None, None, 50)
      assert page == {"lines": [], "has_more": False}
    async with as_user(session, w.user_id, w.company_id):
      assert await get_dimension_cross_buckets(session, w.company_id, w.period_id, "1", "6", None, None) != []
