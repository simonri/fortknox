"""Port of tests/pg/vat-totals-shape-pass.pg.test.ts: the momsredovisning shapes read in one pass give the same figure as the
correlated subqueries they replaced (crm#1331, migration 20261021000500).

The old bodies (20261015030000, the latest before that change) are created as pg_temp functions
(accounted_vat_totals_before.sql) and run against the same ledger as the port: a year of verifikat covering every shape and
every near miss (a business verifikat on the skattekonto, a bidrag received on it, 2650 paid from it, a settlement with a
cost line, öresavrundning, a tagged settlement, an ordinary storno pair). No opening balance is seeded: those changed on
purpose (crm#1333, test_pg_vat_totals_carried_entries.py). Every month, every quarter and the year must come back identical,
and the drill-down as the identical rows, account by account. get_vat_ruta_source_lines' keyset paging is tested on the same
year.
"""

import calendar
from datetime import date, timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.fixtures.kontantmetod_carry import CashCompany, next_seq, storno_entry
from api.tests.fixtures.pg import Line, as_user, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.vat import twins
from api.vat.service import get_vat_declaration_totals, get_vat_ruta_source_lines
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]

RUTA_ACCOUNTS = ["2611", "2614", "2641", "2645", "3001", "3980"]
NET_ACCOUNTS = ["2650", "1650"]
ALL_ACCOUNTS = [*RUTA_ACCOUNTS, *NET_ACCOUNTS]

# One verifikat of each kind; the seed cycles through them over the year.
KINDS: list[tuple[str, tuple[Line, ...]]] = [
  ("invoice_created", (Line("1930", 1250), Line("3001", 0, 1000), Line("2611", 0, 250))),
  ("manual", (Line("2641", 80), Line("6110", 320), Line("1930", 0, 400))),
  ("manual", (Line("2645", 25), Line("2614", 0, 25), Line("4535", 100), Line("2440", 0, 100))),
  # Shape 1: a declaration account and 2650, plus one with a cost line, plus 1650.
  ("manual", (Line("2611", 250), Line("2641", 0, 80), Line("2650", 0, 170))),
  ("manual", (Line("2611", 100), Line("2650", 0, 90), Line("6570", 0, 10))),
  ("manual", (Line("2641", 0, 80), Line("1650", 80))),
  # Shape 2: pure 26xx against the skattekonto, with and without öresavrundning.
  ("manual", (Line("1630", 300), Line("2611", 0, 300))),
  ("manual", (Line("2611", "100.4"), Line("1630", 0, 100), Line("3740", 0, "0.4"))),
  # Near misses that keep counting.
  ("manual", (Line("5410", 400), Line("2641", 100), Line("1630", 0, 500))),
  ("manual", (Line("1630", 1000), Line("3980", 0, 1000))),
  ("manual", (Line("2650", 150), Line("1630", 0, 150))),
  # Tagged: left out by source type, never listed as shaped.
  ("vat_settlement", (Line("2611", 250), Line("2650", 0, 250))),
]

YEAR = (date(2026, 1, 1), date(2026, 12, 31))
FIRST_QUARTER = (date(2026, 1, 1), date(2026, 3, 31))


def months(first: int, last: int) -> tuple[date, date]:
  return date(2026, first, 1), date(2026, last, calendar.monthrange(2026, last)[1])


PERIODS = [*(months(m, m) for m in range(1, 13)), *(months(q, q + 2) for q in (1, 4, 7, 10)), YEAR]


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> CashCompany:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id)
  period_id = await insert_fiscal_period(session, user_id, company_id)
  company = CashCompany(user_id, company_id, period_id, period_id)
  for i in range(360):
    source_type, lines = KINDS[i % len(KINDS)]
    day = YEAR[0] + timedelta(days=i)
    entry_id = await insert_posted_journal_entry(
      session,
      company.seeded,
      voucher_number=next_seq() % 1_000_000_000,
      entry_date=day,
      description=f"shape pass {i}",
      source_type=source_type,
      lines=lines,
    )
    # Every 25th verifikat is annulled the next week: an ordinary storno pair.
    if i % 25 == 0:
      await storno_entry(session, company, entry_id, on=day + timedelta(days=7))
  await twins.create_twins(session, "accounted_vat_totals_before.sql")
  return company


class TestTheShapesInOnePass:
  async def test_returns_the_identical_figure_and_drill_down(self, session: AsyncSession, company: CashCompany) -> None:
    shaped = 0
    for start, end in PERIODS:
      now = await get_vat_declaration_totals(session, company.company_id, start, end, ALL_ACCOUNTS, RUTA_ACCOUNTS, NET_ACCOUNTS)
      before = await twins.sql_totals(session, company.company_id, start, end, ALL_ACCOUNTS, RUTA_ACCOUNTS, NET_ACCOUNTS, "old_vat_totals")
      # The old payload's three keys, unchanged; counted_opening_balances is the one added key, empty here (no opening
      # balance is seeded).
      assert now == {**before, "counted_opening_balances": []}, (start, end)
      shaped += len(now["settlement_shaped_entries"])
    # The fixture really exercises both shapes (5 of the 12 kinds are shaped).
    assert shaped > 100

    listed = 0
    for start, end in (FIRST_QUARTER, YEAR):
      for account in ALL_ACCOUNTS:
        arguments = (session, company.company_id, start, end, [account], RUTA_ACCOUNTS, NET_ACCOUNTS)
        rows = await get_vat_ruta_source_lines(*arguments)
        listed += len(rows)
        assert rows == await twins.sql_lines(*arguments, name="old_vat_ruta_source_lines"), (start, end, account)
    assert listed > 200


class TestRutaSourceLinesPaging:
  async def test_pages_through_every_line_once_and_reads_nothing_for_a_stranger(self, session: AsyncSession, company: CashCompany) -> None:
    arguments = (session, company.company_id, *YEAR, ALL_ACCOUNTS, RUTA_ACCOUNTS, NET_ACCOUNTS)
    whole = await twins.lines_of(*arguments)
    paged: list[UUID] = []
    cursor: twins.Cursor | None = None
    while len(paged) < len(whole):
      page = await twins.lines_of(*arguments, cursor=cursor, limit=50)
      assert page, "the pages end before the lines do"
      paged += [row["line_id"] for row in page]
      last = page[-1]
      cursor = (last["entry_date"], last["voucher_number"], last["journal_entry_id"], last["line_id"])
    assert paged == [row["line_id"] for row in whole]
    assert await twins.lines_of(*arguments, cursor=cursor) == []
    # The limit is held to 1..501, and a cursor without a line id skips the rest of its verifikat.
    assert [len(await twins.lines_of(*arguments, limit=limit)) for limit in (0, None)] == [1, len(whole)]
    first = whole[0]
    after = await twins.lines_of(*arguments, cursor=(first["entry_date"], first["voucher_number"], first["journal_entry_id"], None))
    assert first["journal_entry_id"] not in {row["journal_entry_id"] for row in after}

    async with as_user(session, company.user_id):
      assert await get_vat_ruta_source_lines(*arguments) == whole
    async with as_user(session, await insert_user(session)):
      assert await get_vat_ruta_source_lines(*arguments) == []
