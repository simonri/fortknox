"""Port of tests/pg/vat-declaration-ledger-days.pg.test.ts: the momsdeklaration figure and its drill-down read the period
through vat_declaration_special_entries and, once the company is built, through ledger_account_days (migration
20261023094030). They must return exactly what the bodies they replace returned: 20261021000500's, created as pg_temp
functions (tests/vat/accounted_vat_totals_before_days.sql) and run against the same ledgers.

The ledgers hold every class those bodies tell apart:

- both momsredovisning shapes (2650/1650 with a declaration account; a pure 26xx movement against the skattekonto, with and
  without 3740) and their near misses, a tagged vat_settlement, an enskild firma's 2012;
- storno pairs and a rättelse (storno plus correction);
- the opening balance chains: an IB on the period's first day with its storno and replacement (carried), IBs dated inside a
  period with nothing earlier in it (counted) with a 2650 line, their storno and a rättelse, an IB booking a resultatkonto
  (an ordinary verifikat), a year-end roll-forward into a räkenskapsår starting mid-quarter with the earlier verifikat in
  the books (carried) and its storno;
- the kontantmetod cut-off and its vändning (left out);
- a posted bokslut (left out) and a reversed one with its storno (kept).

Every month, quarter and year and some odd ranges must give the identical figure, for two account-list shapes (the app's,
and a measured list that leaves out declaration accounts), and every page of the drill-down the identical rows: for built
companies and for companies the build cron has not reached, as no user and as the company's own.

Differences from the TS: the ledgers are committed once per module to a scratch database, and each case reads them in a
transaction it rolls back. The stranger's empty answer comes from the port's own member guard; the old body left that to
RLS, which Fortknox has none of (PLAN 4.1 step 4), so it is not asked there.
"""

import asyncio
from calendar import monthrange
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.fixtures.kontantmetod_carry import CashCompany, mark_reversed, next_seq, post_storno, storno_entry
from api.tests.fixtures.pg import Line, as_user, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user, scalar
from api.tests.fixtures.scratch import scratch_database
from api.tests.vat import twins
from api.vat.service import get_vat_declaration_totals, get_vat_ruta_source_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

RUTA_ACCOUNTS = ["2611", "2614", "2621", "2641", "2645", "3001", "3308", "3980", "4535"]
NET_ACCOUNTS = ["2650", "1650"]
# What the app passes as the measured accounts: the declaration and net accounts, plus a company account.
APP_MEASURED = [*RUTA_ACCOUNTS, *NET_ACCOUNTS, "3041"]
# A measured list without most declaration accounts: shape 1 reads only what is measured.
NARROW_MEASURED = ["2611", "2650", "3001", "1930"]
DRILL_ACCOUNT_LISTS = [*([a] for a in (*RUTA_ACCOUNTS, *NET_ACCOUNTS, "3041", "1630", "2012")), ["2611", "2621"], ["3308", "3001", "3041"]]

type Row = tuple[str, int | str, int | str]
type Period = tuple[date, date]


def span(first: str, last: str) -> Period:
  return date.fromisoformat(first), date.fromisoformat(last)


def months(offset: int, count: int) -> Period:
  """`count` whole months, the first one `offset` months after January 2025."""
  year, month = divmod(offset + count - 1, 12)
  return date(2025 + offset // 12, offset % 12 + 1, 1), date(2025 + year, month + 1, monthrange(2025 + year, month + 1)[1])


PERIODS = [
  *(months(offset, 1) for offset in range(25)),
  *(months(offset, 3) for offset in range(0, 25, 3)),
  span("2025-01-01", "2025-12-31"),
  span("2026-01-01", "2026-12-31"),
  span("2025-05-01", "2026-04-30"),
  span("2026-05-01", "2027-04-30"),
  span("2025-12-15", "2026-01-15"),
  span("2026-01-01", "2026-01-01"),
  span("2026-01-02", "2026-03-31"),
  span("2026-02-10", "2026-02-28"),
  span("2026-02-11", "2026-03-31"),
  span("2026-12-31", "2026-12-31"),
  span("2025-01-01", "2027-12-31"),
]

# Periods the drill-down is paged through for every account list.
DRILL_PERIODS = [
  span("2026-01-01", "2026-03-31"),
  span("2026-04-01", "2026-06-30"),
  span("2026-10-01", "2026-12-31"),
  span("2026-02-01", "2026-02-28"),
  span("2026-12-01", "2027-01-31"),
  span("2026-01-01", "2026-12-31"),
]

SALE: list[Row] = [("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)]

# One verifikat of each kind; the busy ledgers cycle through them.
KINDS: list[tuple[str, list[Row]]] = [
  ("invoice_created", SALE),
  ("manual", [("2641", 80, 0), ("6110", 320, 0), ("1930", 0, 400)]),
  ("manual", [("2645", 25, 0), ("2614", 0, 25), ("4535", 100, 0), ("2440", 0, 100)]),
  ("invoice_created", [("1510", 560, 0), ("3041", 0, 500), ("2621", 0, 60)]),
  ("manual", [("1930", 900, 0), ("3308", 0, 900)]),
  # Shape 1: a declaration account and 2650, with a cost line, and 1650.
  ("manual", [("2611", 250, 0), ("2641", 0, 80), ("2650", 0, 170)]),
  ("manual", [("2611", 100, 0), ("2650", 0, 90), ("6570", 0, 10)]),
  ("manual", [("2641", 0, 80), ("1650", 80, 0)]),
  # Shape 2: pure 26xx against the skattekonto, with and without öresavrundning.
  ("manual", [("1630", 300, 0), ("2611", 0, 300)]),
  ("manual", [("2611", "100.4", 0), ("1630", 0, 100), ("3740", 0, "0.4")]),
  # Near misses that keep counting.
  ("manual", [("5410", 400, 0), ("2641", 100, 0), ("1630", 0, 500)]),
  ("manual", [("1630", 1000, 0), ("3980", 0, 1000)]),
  ("manual", [("2650", 150, 0), ("1630", 0, 150)]),
  ("manual", [("1930", 500, 0), ("2650", 0, 500)]),
  # Tagged: left out by its source type.
  ("vat_settlement", [("2611", 250, 0), ("2650", 0, 250)]),
]

FIRM_KINDS: list[list[Row]] = [
  [("2012", 300, 0), ("2611", 0, 300)],
  [("1630", 200, 0), ("2641", 0, 200)],
  [("2012", 100, 0), ("3980", 0, 100)],
  [("2611", "100.4", 0), ("2012", 0, 100), ("3740", 0, "0.4")],
  SALE,
  [("2641", 50, 0), ("6110", 200, 0), ("2012", 0, 250)],
]


@dataclass
class Ledger:
  session: AsyncSession
  user_id: UUID
  company_id: UUID
  period_ids: dict[str, UUID]

  def company(self, year: str) -> CashCompany:
    return CashCompany(self.user_id, self.company_id, self.period_ids[year], self.period_ids[year])

  async def post(
    self, year: str, on: str | date, rows: list[Row], source_type: str = "manual", source_id: UUID | None = None, corrects: UUID | None = None
  ) -> UUID:
    day = date.fromisoformat(on) if isinstance(on, str) else on
    return await insert_posted_journal_entry(
      self.session,
      self.company(year).seeded,
      voucher_number=next_seq() % 1_000_000_000,
      entry_date=day,
      description=f"ledger days parity {day}",
      source_type=source_type,
      source_id=source_id,
      correction_of_id=corrects,
      lines=[Line(*row) for row in rows],
    )

  async def storno(self, year: str, entry_id: UUID, on: str | date) -> None:
    day = date.fromisoformat(on) if isinstance(on, str) else on
    await storno_entry(self.session, self.company(year), entry_id, on=day)

  async def correct(self, year: str, entry_id: UUID, rows: list[Row], on: str) -> None:
    """correctEntry's writes: the storno, the rättelse (correction_of_id), the original marked reversed."""
    storno_id = await post_storno(self.session, self.company(year), entry_id, on=date.fromisoformat(on))
    await self.post(year, on, rows, "correction", corrects=entry_id)
    await mark_reversed(self.session, entry_id, storno_id)

  async def close_with(self, year: str, entry_id: UUID) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :e WHERE id = :p"), {"e": entry_id, "p": self.period_ids[year]})


async def seed_ledger(session: AsyncSession, entity_type: str, *years: tuple[str, str, str]) -> Ledger:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id)
  period_ids = {}
  for name, start, end in years:
    first, last = span(start, end)
    period_ids[name] = await insert_fiscal_period(session, user_id, company_id, name=name, period_start=first, period_end=last)
  return Ledger(session, user_id, company_id, period_ids)


async def busy_company(session: AsyncSession) -> Ledger:
  """A: a busy aktiebolag over three calendar years."""
  a = await seed_ledger(session, "aktiebolag", *((year, f"{year}-01-01", f"{year}-12-31") for year in ("2025", "2026", "2027")))
  for i in range(120):
    source_type, rows = KINDS[i % len(KINDS)]
    await a.post("2025", date(2025, 1, 2) + timedelta(days=i * 3), rows, source_type)
  closing_2025 = await a.post("2025", "2025-12-31", [("3001", 8000, 0), ("3308", 7200, 0), ("2099", 0, 15200)], "year_end")
  await a.close_with("2025", closing_2025)
  # Last year's VAT carried in on the first day, annulled and booked again.
  balances: list[Row] = [("2641", 500, 0), ("2645", 100, 0), ("2614", 0, 100), ("2650", 0, 300), ("2099", 0, 200)]
  await a.storno("2026", await a.post("2026", "2026-01-01", balances, "opening_balance"), "2026-01-01")
  await a.post("2026", "2026-01-01", [("1650", 396, 0), ("2099", 0, 396)], "opening_balance")
  # Marked as an opening balance in bank reconciliation: an ordinary purchase.
  await a.post("2026", "2026-01-15", [("6540", 100, 0), ("2645", 25, 0), ("2614", 0, 25), ("1930", 0, 100)], "opening_balance")
  for i in range(360):
    source_type, rows = KINDS[i % len(KINDS)]
    day = date(2026, 1, 2) + timedelta(days=i)
    entry_id = await a.post("2026", day, rows, source_type)
    # Every 25th verifikat is annulled the next week: an ordinary storno pair.
    if i % 25 == 0:
      await a.storno("2026", entry_id, day + timedelta(days=7))
  sale = await a.post("2026", "2026-03-03", SALE)
  await a.correct("2026", sale, [("1930", 1500, 0), ("3001", 0, 1200), ("2611", 0, 300)], "2026-03-20")
  # The 2026 bokslut, booked and then undone: reversed with its storno, both kept.
  closing_2026 = await a.post("2026", "2026-12-31", [("3001", 90000, 0), ("2099", 0, 90000)], "year_end")
  await a.close_with("2026", closing_2026)
  await a.storno("2026", closing_2026, "2026-12-31")
  # The legacy kontantmetod cut-off and its vändning on the next year's first day.
  cutoffs: list[tuple[str, str, str, list[Row]]] = [
    ("receivable", "2026", "2026-12-31", [("1510", 1250, 0), ("3001", 0, 1000), ("2618", 0, 250)]),
    ("receivable_reversal", "2027", "2027-01-01", [("1510", 0, 1250), ("3001", 1000, 0), ("2618", 250, 0)]),
    ("payable", "2026", "2026-12-31", [("2440", 0, 500), ("2648", 100, 0), ("6110", 400, 0)]),
    ("payable_reversal", "2027", "2027-01-01", [("2440", 500, 0), ("2648", 0, 100), ("6110", 0, 400)]),
  ]
  for kind, year, day_text, rows in cutoffs:
    entry_id = await a.post(year, day_text, rows, "year_end", a.period_ids["2026"])
    await session.execute(
      text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :p, :kind, :e)"),
      {"c": a.company_id, "p": a.period_ids["2026"], "kind": kind, "e": entry_id},
    )
  await a.post("2027", "2027-01-12", SALE, "invoice_created")
  await a.post("2027", "2027-01-20", [("2611", 250, 0), ("2650", 0, 250)])
  return a


async def migrated_company(session: AsyncSession) -> Ledger:
  """B: a migration on 10 February: opening balances dated inside the period with nothing of it before them in the books."""
  b = await seed_ledger(session, "aktiebolag", ("2026", "2026-01-01", "2026-12-31"))
  counted = await b.post("2026", "2026-02-10", [("2641", 40, 0), ("2611", 0, 500), ("2650", 0, 300), ("1930", 760, 0)], "opening_balance")
  await b.storno("2026", counted, "2026-02-10")
  await b.post("2026", "2026-02-10", [("2641", 40, 0), ("2611", 0, 500), ("1930", 460, 0)], "opening_balance")
  corrected = await b.post("2026", "2026-02-10", [("2645", 30, 0), ("2614", 0, 30), ("1650", 0, "0.5"), ("2099", "0.5", 0)], "opening_balance")
  await b.correct("2026", corrected, [("2641", 30, 0), ("2099", 0, 30)], "2026-02-10")
  for i in range(70):
    source_type, rows = KINDS[i % len(KINDS)]
    await b.post("2026", date(2026, 2, 11) + timedelta(days=i * 2), rows, source_type)
  return b


async def broken_year_company(session: AsyncSession) -> Ledger:
  """C: a räkenskapsår starting 1 May; the roll-forward dates its IB inside Q2."""
  c = await seed_ledger(session, "aktiebolag", ("2025/26", "2025-05-01", "2026-04-30"), ("2026/27", "2026-05-01", "2027-04-30"))
  await c.post("2025/26", "2026-04-15", SALE)
  await c.post("2025/26", "2026-04-28", [("2611", 250, 0), ("2641", 0, 80), ("2650", 0, 170)])
  rolled = await c.post("2026/27", "2026-05-01", [("1930", 0, 250), ("2611", 0, 250), ("2099", 500, 0)], "opening_balance")
  await c.post("2026/27", "2026-06-10", [("1930", 625, 0), ("3001", 0, 500), ("2611", 0, 125)])
  await c.storno("2026/27", rolled, "2026-05-01")
  return c


async def sole_trader(session: AsyncSession) -> Ledger:
  """D: an enskild firma, whose skattekonto shape also reads 2012."""
  d = await seed_ledger(session, "enskild_firma", ("2026", "2026-01-01", "2026-12-31"))
  for i in range(60):
    await d.post("2026", date(2026, 1, 3) + timedelta(days=i * 6), FIRM_KINDS[i % len(FIRM_KINDS)])
  return d


@dataclass(frozen=True)
class Books:
  user_id: UUID
  company_id: UUID


@dataclass(frozen=True)
class Seed:
  url: str
  ledgers: list[Books]


@pytest.fixture(scope="module")
def seed(worker_id: str) -> Iterator[Seed]:
  async def write(url: str) -> list[Books]:
    db = create_async_engine(url)
    try:
      async with AsyncSession(db) as session:
        ledgers = [await build(session) for build in (busy_company, migrated_company, broken_year_company, sole_trader)]
        await session.commit()
        return [Books(ledger.user_id, ledger.company_id) for ledger in ledgers]
    finally:
      await db.dispose()

  with scratch_database(worker_id, "vat_ledger_days") as url:
    yield Seed(url, asyncio.run(write(url)))


@pytest_asyncio.fixture
async def db(seed: Seed) -> AsyncIterator[AsyncSession]:
  """The committed ledgers with the bodies before ledger_account_days in pg_temp; what a case writes is rolled back."""
  engine = create_async_engine(seed.url)
  try:
    async with AsyncSession(engine) as session:
      # The old bodies call skattekonto_shape_accounts of the first file.
      await twins.create_twins(session)
      await twins.create_twins(session, "accounted_vat_totals_before_days.sql")
      yield session
  finally:
    await engine.dispose()


async def built(db: AsyncSession, seed: Seed) -> int:
  """How many of the ledgers' companies the readers take from the summaries."""
  ids = [ledger.company_id for ledger in seed.ledgers]
  return await scalar(db, "SELECT count(*) FROM ledger_account_days_companies WHERE company_id = ANY(:ids)", ids=ids)


async def compare_figures(db: AsyncSession, ledgers: list[Books], measured_lists: list[list[str]]) -> tuple[list[str], int, int]:
  """Every (ledger, period, account list) whose figure differs, and how many shaped and counted entries were seen."""
  differing: list[str] = []
  shaped = counted_opening_balances = 0
  for ledger in ledgers:
    for start, end in PERIODS:
      for measured in measured_lists:
        arguments = (db, ledger.company_id, start, end, measured, RUTA_ACCOUNTS, NET_ACCOUNTS)
        now = await get_vat_declaration_totals(*arguments)
        if now != await twins.sql_totals(*arguments, name="old_vat_totals"):
          differing.append(f"{ledger.company_id} {start}..{end} {len(measured)}")
        shaped += len(now["settlement_shaped_entries"])
        counted_opening_balances += len(now["counted_opening_balances"])
  return differing, shaped, counted_opening_balances


async def compare_drill_downs(db: AsyncSession, ledgers: list[Books]) -> tuple[list[str], int]:
  """Every drill-down page that differs, paging 7 rows at a time from the old body's cursor."""
  differing: list[str] = []
  rows_seen = 0
  for ledger in ledgers:
    for start, end in DRILL_PERIODS:
      for accounts in DRILL_ACCOUNT_LISTS:
        cursor: twins.Cursor | None = None
        arguments = (db, ledger.company_id, start, end, accounts, RUTA_ACCOUNTS, NET_ACCOUNTS)
        for page in range(200):
          now = await get_vat_ruta_source_lines(*arguments, *(cursor or (None, None, None, None)), limit=7)
          before = await twins.sql_lines(*arguments, cursor=cursor, limit=7, name="old_vat_ruta_source_lines")
          if now != before:
            differing.append(f"{ledger.company_id} {start}..{end} {','.join(accounts)} page {page}")
          rows_seen += len(before)
          if len(before) < 7:
            break
          last = before[-1]
          cursor = (last["entry_date"], last["voucher_number"], last["journal_entry_id"], last["line_id"])
  return differing, rows_seen


class TestTheMomsdeklarationThroughLedgerAccountDays:
  async def test_reads_built_companies_from_ledger_account_days(self, db: AsyncSession, seed: Seed) -> None:
    assert await built(db, seed) == len(seed.ledgers) == 4
    # The stored days decide the figure: without them a built company has none.
    ledger = seed.ledgers[0]
    arguments = (db, ledger.company_id, *span("2026-01-01", "2026-12-31"), APP_MEASURED, RUTA_ACCOUNTS, NET_ACCOUNTS)
    assert (await get_vat_declaration_totals(*arguments))["totals"] != []
    await db.execute(text("DELETE FROM ledger_account_days WHERE company_id = :c"), {"c": ledger.company_id})
    assert (await get_vat_declaration_totals(*arguments))["totals"] == []

  async def test_returns_the_identical_figure_for_every_period_and_both_account_lists(self, db: AsyncSession, seed: Seed) -> None:
    differing, shaped, counted_opening_balances = await compare_figures(db, seed.ledgers, [APP_MEASURED, NARROW_MEASURED])
    assert differing == []
    # The ledgers really exercise the shapes and the counted opening balances.
    assert shaped > 500
    assert counted_opening_balances > 0

  async def test_lists_the_identical_drill_down_rows_on_every_page(self, db: AsyncSession, seed: Seed) -> None:
    differing, rows_seen = await compare_drill_downs(db, seed.ledgers)
    assert differing == []
    assert rows_seen > 1000

  async def test_returns_the_identical_figure_and_drill_down_to_the_companys_own_user(self, db: AsyncSession, seed: Seed) -> None:
    for ledger in seed.ledgers:
      async with as_user(db, ledger.user_id, ledger.company_id):
        differing, shaped, _ = await compare_figures(db, [ledger], [APP_MEASURED])
        assert differing == []
        assert shaped > 0
        listed = 0
        for start, end in DRILL_PERIODS:
          for accounts in DRILL_ACCOUNT_LISTS:
            arguments = (db, ledger.company_id, start, end, accounts, RUTA_ACCOUNTS, NET_ACCOUNTS)
            rows = await get_vat_ruta_source_lines(*arguments, limit=501)
            assert rows == await twins.sql_lines(*arguments, name="old_vat_ruta_source_lines"), (start, end, accounts)
            listed += len(rows)
        assert listed > 0

  async def test_another_companys_user_sees_nothing_of_the_ledger(self, db: AsyncSession, seed: Seed) -> None:
    outsider = await insert_user(db)
    other_company = await insert_company(db, outsider)
    await insert_company_member(db, other_company, outsider)
    arguments = (db, seed.ledgers[0].company_id, *span("2026-01-01", "2026-12-31"), APP_MEASURED, RUTA_ACCOUNTS, NET_ACCOUNTS)
    async with as_user(db, outsider, other_company):
      now = await get_vat_declaration_totals(*arguments)
      assert await get_vat_ruta_source_lines(*arguments) == []
    assert now == {"totals": [], "settlement_shaped_entries": [], "source_type_counts": {}, "counted_opening_balances": []}

  async def test_returns_the_identical_figure_and_drill_down_before_the_build_cron_reaches_the_company(self, db: AsyncSession, seed: Seed) -> None:
    ids = [ledger.company_id for ledger in seed.ledgers]
    await db.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = ANY(:ids)"), {"ids": ids})
    assert await built(db, seed) == 0
    differing, shaped, _ = await compare_figures(db, seed.ledgers, [APP_MEASURED, NARROW_MEASURED])
    assert differing == []
    assert shaped > 500
    drill_differing, _ = await compare_drill_downs(db, seed.ledgers)
    assert drill_differing == []
