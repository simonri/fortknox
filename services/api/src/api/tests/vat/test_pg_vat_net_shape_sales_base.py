"""Port of tests/pg/vat-net-shape-sales-base.pg.test.ts: shape 1 of vat_declaration_special_entries leaves a sale or a
purchase with a same-side 2650/1650 line to the rutor (migration 20261127171804): no declaration-account line stands against
a 2650/1650 line, and one of the declaration lines is a sales or purchase base (a declaration account outside 26xx).

The reported case, with illustrative amounts: an ordinary domestic sale (3001 and 2611 in credit against the bank) with VAT
of another scheme booked straight to 2650 next to it, also in credit. The accounts alone made it a momsredovisning: the rutor
left the whole verifikat out and the period counted as settled by it.

What keeps the shape: every verifikat with a declaration-account line against a 2650/1650 line, each with its storno, and a
verifikat whose only declaration lines are 26xx next to a same-side 2650/1650 line: it moves VAT balances (a write-off, a
transfer to the owner) and is bookkeeping about the declaration.

The account lists are the real ones the app passes.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.tests.fixtures.kontantmetod_carry import CashCompany, next_seq, storno_entry
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, seed_company
from api.tests.vat import twins
from api.tests.vat.twins import balance_of, shaped
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]

ALL_ACCOUNTS = [*VAT_ACCOUNTS, *VAT_SETTLEMENT_NET_ACCOUNTS]
START, END = date(2026, 1, 1), date(2026, 3, 31)

type Row = tuple[str, int | str, int | str]

SALE_WITH_2650_LINE: list[Row] = [("1930", 1350, 0), ("3001", 0, 1000), ("2611", 0, 250), ("2650", 0, 100)]

# A sale or a purchase with a same-side 2650/1650 line: read by the rutor.
READ: dict[str, list[Row]] = {
  "a sale with a 2650 line next to it, all in credit": SALE_WITH_2650_LINE,
  "the same in debit, as its storno books it": [(account, credit, debit) for account, debit, credit in SALE_WITH_2650_LINE],
  "a sale whose output VAT was booked on 2650": [("1510", 1250, 0), ("3001", 0, 1000), ("2650", 0, 250)],
  "a grant on 3980 next to a VAT refund on the skattekonto": [("1630", 30000, 0), ("3980", 0, 24000), ("1650", 0, 6000)],
}

# Only 26xx declaration lines next to a same-side 2650/1650 line: still a momsredovisning.
MOVES_VAT_BALANCES: dict[str, list[Row]] = {
  "a write-off of VAT balances to a cost": [("2641", 0, 488), ("2650", 0, 891), ("6992", 1379, 0)],
  "VAT balances moved to the owner": [("2641", 0, 475), ("1650", 0, 6369), ("2012", 6844, 0)],
  "a purchase whose only declaration line is 2641, next to a 1650 line": [("6110", 400, 0), ("2641", 100, 0), ("1650", 50, 0), ("1930", 0, 550)],
}

# A declaration-account line against a 2650/1650 line: a momsredovisning, as before.
AGAINST: dict[str, list[Row]] = {
  "a classic momsredovisning": [("2611", 250, 0), ("2641", 0, 80), ("2650", 0, 170)],
  "one with a small cost line": [("2611", 100, 0), ("2650", 0, 90), ("6570", 0, 10)],
  "a refund period: output VAT in debit next to 1650, input VAT against it": [("2611", 100, 0), ("2641", 0, 400), ("1650", 300, 0)],
  "a settle-and-pay voucher that debits last period's 2650": [
    *(("2611", 1000, 0), ("2641", 0, 400), ("2650", 0, 600)),
    *(("2650", 500, 0), ("1930", 0, 500)),
  ],
  "a year-end voucher that clears the VAT next to a sales line": [("1510", 1000, 0), ("3001", 0, 1000), ("2611", 250, 0), ("2650", 0, 250)],
  "a historical correction with a 2650 leg": [
    *(("5420", "1000.4", 0), ("2645", 0, "1000.4"), ("2614", "1000.4", 0)),
    *(("2650", 0, 1000), ("3740", 0, "0.4")),
  ],
  "a correction that moves output VAT to 1650 next to a sales correction": [("2611", 300, 0), ("3001", 300, 0), ("3988", 0, 300), ("1650", 0, 300)],
  "a sale mixed with a refund whose VAT stands against the 2650 line": [
    *SALE_WITH_2650_LINE,
    *(("3001", 100, 0), ("2611", 25, 0), ("1930", 0, 125)),
  ],
}


class Books:
  def __init__(self, session: AsyncSession, company: CashCompany) -> None:
    self.session = session
    self.company = company

  async def post(self, rows: list[Row], on: date = date(2026, 2, 10)) -> UUID:
    return await insert_posted_journal_entry(
      self.session,
      self.company.seeded,
      voucher_number=next_seq() % 1_000_000_000,
      entry_date=on,
      description="net shape sales base",
      lines=[Line(*row) for row in rows],
    )

  async def storno(self, entry_id: UUID) -> UUID:
    return await storno_entry(self.session, self.company, entry_id, on=date(2026, 2, 12))

  async def figure(self) -> dict[str, Any]:
    return await twins.totals_of(self.session, self.company.company_id, START, END, ALL_ACCOUNTS, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)

  async def drilled(self, account: str) -> set[UUID]:
    rows = await twins.lines_of(self.session, self.company.company_id, START, END, [account], VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)
    return {row["journal_entry_id"] for row in rows}


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  s = await seed_company(session)
  return Books(session, CashCompany(s.user_id, s.company_id, s.fiscal_period_id, s.fiscal_period_id))


class TestNetShapeSalesBase:
  async def test_reads_a_sale_with_a_2650_line_next_to_a_real_momsredovisning_that_stays_out(self, books: Books) -> None:
    sale = await books.post(SALE_WITH_2650_LINE)
    settlement = await books.post([("2611", 250, 0), ("2650", 0, 250)], END)

    read = await books.figure()
    assert shaped(read) == {settlement}
    # The rutor read the sale and nothing of the momsredovisning.
    assert balance_of(read, "3001") == (0, 1000)
    assert balance_of(read, "2611") == (0, 250)
    assert balance_of(read, "2650") == (0, 100)
    # The drill-down lists what the figure sums.
    for account in ("3001", "2611"):
      assert await books.drilled(account) == {sale}

  async def test_leaves_one_sale_of_a_correction_chain(self, books: Books) -> None:
    original = await books.post(SALE_WITH_2650_LINE)
    await books.storno(original)
    await books.post(SALE_WITH_2650_LINE, date(2026, 2, 12))

    read = await books.figure()
    assert shaped(read) == set()
    # All three are read, so the annulled pair nets out and the replacement is left.
    assert balance_of(read, "3001") == (1000, 2000)
    assert balance_of(read, "2611") == (250, 500)

  @pytest.mark.parametrize("rows", READ.values(), ids=READ.keys())
  async def test_reads(self, books: Books, rows: list[Row]) -> None:
    await books.post(rows)
    assert shaped(await books.figure()) == set()

  @pytest.mark.parametrize("rows", MOVES_VAT_BALANCES.values(), ids=MOVES_VAT_BALANCES.keys())
  async def test_still_takes_a_move_of_vat_balances_for_a_momsredovisning(self, books: Books, rows: list[Row]) -> None:
    entry = await books.post(rows)
    read = await books.figure()
    assert shaped(read) == {entry}
    assert balance_of(read, "2641") == (0, 0)

  @pytest.mark.parametrize("rows", AGAINST.values(), ids=AGAINST.keys())
  async def test_still_takes_a_line_against_2650_or_1650_for_a_momsredovisning_and_its_storno(self, books: Books, rows: list[Row]) -> None:
    entry = await books.post(rows)
    assert shaped(await books.figure()) == {entry}
    # Its storno changes the side of every line, so it stays one too and the annulled pair never reaches the rutor.
    storno = await books.storno(entry)
    assert shaped(await books.figure()) == {entry, storno}
