"""Port of tests/pg/vat-totals-carried-entries.pg.test.ts: an opening balance feeds the momsdeklaration only when it is dated
inside the declared period with nothing of the period before it in the books, and a storno or rättelse always follows the IB
at its root (crm#1333, migration 20261021000500).

The case behind the ticket, anonymised: a SIE opening balance carried 2641, 2645, 2614 and 2650 balances into the year.
Correcting the opening balances stornoed it and booked a new one without 26xx. Both VAT functions kept the original IB in the
rutor (opening balances were exempt from the shapes) and dropped its storno as a "momsredovisning" (it carries a 2650 line
and is no opening balance), so rutor 30 and 48 still held the old balances with nothing taking them out.

For a company that keeps books, VAT belongs to the period in which it is booked or should have been booked (ML 2023:200
7 kap. 14 § and 31 §; SFL 26 kap. 5 § 2 st., 10-11 §§). An IB on the period's first day carries only earlier periods: it, its
storno and its rättelse (and theirs, down the chain) leave the declaration together. An IB dated inside the period counts
only when nothing of the period before it is in the books (a migration mid-period: it is the only carrier of those days);
with those verifikat in the books (the year-end roll-forward into a räkenskapsår starting mid-period) it would count them
twice and stays out. A counted chain is kept out of the momsredovisning shapes so a pair still nets to zero.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.fixtures.kontantmetod_carry import CashCompany, mark_reversed, next_seq, post_storno, storno_entry
from api.tests.fixtures.pg import Line, insert_company, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.vat import twins
from api.tests.vat.twins import balance_of
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]

# A representative slice of ACCOUNT_RUTA; the full list is a parameter.
RUTA_ACCOUNTS = ["2611", "2614", "2641", "2645", "3001"]
NET_ACCOUNTS = ["2650", "1650"]
ALL_ACCOUNTS = [*RUTA_ACCOUNTS, *NET_ACCOUNTS]
START, END = date(2026, 1, 1), date(2026, 3, 31)

type Row = tuple[str, int | str, int | str]

PURCHASE: list[Row] = [("2641", 80, 0), ("6110", 320, 0), ("1930", 0, 400)]
# A migration: January's VAT, whose verifikat are not in the books, plus last year's 2650 debt.
MIGRATED: list[Row] = [("2641", 40, 0), ("2611", 0, 500), ("2650", 0, 300), ("1930", 760, 0)]


class Books:
  def __init__(self, session: AsyncSession, company: CashCompany) -> None:
    self.session = session
    self.company = company

  async def post(self, rows: list[Row], source_type: str = "manual", on: date = date(2026, 2, 15), **columns: Any) -> UUID:
    return await insert_posted_journal_entry(
      self.session,
      self.company.seeded,
      voucher_number=next_seq() % 1_000_000_000,
      entry_date=on,
      description="carried entries test",
      source_type=source_type,
      lines=[Line(*row) for row in rows],
      **columns,
    )

  async def storno(self, entry_id: UUID, on: date) -> UUID:
    return await storno_entry(self.session, self.company, entry_id, on=on)

  async def correct(self, entry_id: UUID, rows: list[Row], on: date) -> UUID:
    """correctEntry's writes on an entry: its storno, then the rättelse (source_type correction, correction_of_id), then the
    original marked reversed."""
    storno_id = await post_storno(self.session, self.company, entry_id, on=on)
    correction_id = await self.post(rows, "correction", on, correction_of_id=entry_id)
    await mark_reversed(self.session, entry_id, storno_id)
    return correction_id

  async def drill_down(self, accounts: list[str], start: date = START, end: date = END) -> list[dict[str, Any]]:
    return await twins.lines_of(self.session, self.company.company_id, start, end, accounts, RUTA_ACCOUNTS, NET_ACCOUNTS)

  async def figure(self, start: date = START, end: date = END) -> dict[str, Any]:
    """The figure, after checking that the drill-down lists exactly what it sums, account by account."""
    payload = await twins.totals_of(self.session, self.company.company_id, start, end, ALL_ACCOUNTS, RUTA_ACCOUNTS, NET_ACCOUNTS)
    await twins.drill_down_agrees(self.session, self.company.company_id, payload, start, end, ALL_ACCOUNTS, RUTA_ACCOUNTS, NET_ACCOUNTS)
    return payload


def counted(payload: dict[str, Any]) -> list[UUID]:
  return [UUID(entry["id"]) for entry in payload["counted_opening_balances"]]


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  period_id = await insert_fiscal_period(session, user_id, company_id)
  return Books(session, CashCompany(user_id, company_id, period_id, period_id))


class TestOpeningBalancesInTheMomsdeklaration:
  async def test_leaves_an_opening_balance_on_the_periods_first_day_out_of_the_totals_and_out_of_the_shapes(self, books: Books) -> None:
    # Last year's VAT still open on 26xx at the year end, carried in.
    await books.post([("2641", 500, 0), ("2645", 100, 0), ("2614", 0, 100), ("2650", 0, 300), ("2099", 0, 200)], "opening_balance", START)
    # This quarter's own purchase.
    await books.post(PURCHASE)

    payload = await books.figure()
    assert twins.balances(payload) == {"2641": (80, 0)}
    assert payload["settlement_shaped_entries"] == []
    # Still a verifikat of the period: the counts describe the period, not the rutor.
    assert payload["source_type_counts"] == {"opening_balance": 1, "manual": 1}

  async def test_leaves_the_storno_of_an_opening_balance_on_the_first_day_out_with_it(self, books: Books) -> None:
    # The ticket's shape: 26xx balances and a 2650/1650 line in one IB.
    opening = await books.post(
      [("1650", 396, 0), ("2641", "191.08", 0), ("2645", "44.96", 0), ("2614", 0, "44.96"), ("2650", 0, "123.09"), ("2099", 0, "463.99")],
      "opening_balance",
      START,
    )
    # Correcting the opening balances: storno of the IB, a new IB without 26xx.
    await books.storno(opening, START)
    await books.post([("1650", 396, 0), ("2099", 0, 396)], "opening_balance", START)
    # The quarter's own reverse-charge purchase and an ordinary purchase.
    await books.post([("2645", 25, 0), ("2614", 0, 25), ("4535", 100, 0), ("2440", 0, 100)])
    await books.post(PURCHASE)

    payload = await books.figure()
    # Only the quarter's own VAT: ruta 30 = 25, ruta 48 = 80 + 25.
    assert twins.balances(payload) == {"2614": (0, 25), "2645": (25, 0), "2641": (80, 0)}
    assert payload["settlement_shaped_entries"] == []

  async def test_leaves_a_rattelse_of_an_opening_balance_and_the_storno_of_that_rattelse_out(self, books: Books) -> None:
    opening = await books.post([("2641", 200, 0), ("2099", 0, 200)], "opening_balance", START)
    correction = await books.correct(opening, [("2641", 250, 0), ("2099", 0, 250)], START)
    # The rättelse is annulled again: its storno reverses a carried entry.
    await books.storno(correction, START)
    await books.post(PURCHASE)

    payload = await books.figure()
    assert twins.balances(payload) == {"2641": (80, 0)}
    assert payload["settlement_shaped_entries"] == []

  async def test_counts_an_opening_balance_dated_inside_the_period_outside_the_shapes_even_with_a_2650_line(self, books: Books) -> None:
    opening = await books.post(MIGRATED, "opening_balance", date(2026, 2, 1))
    await books.post(PURCHASE, on=date(2026, 3, 10))

    # The quarter holds January through the IB and March through its verifikat.
    quarter = await books.figure()
    assert balance_of(quarter, "2611") == (0, 500)
    assert balance_of(quarter, "2641") == (120, 0)
    assert quarter["settlement_shaped_entries"] == []
    assert counted(quarter) == [opening]
    assert [line["journal_entry_id"] for line in await books.drill_down(["2611"])] == [opening]

    # February's own declaration starts on the IB's date: there it carries only January, an earlier period, and stays out.
    february = await books.figure(date(2026, 2, 1), date(2026, 2, 28))
    assert february["totals"] == []
    assert counted(february) == []

  async def test_nets_an_opening_balance_dated_inside_the_period_and_its_storno_to_zero(self, books: Books) -> None:
    opening = await books.post(MIGRATED, "opening_balance", date(2026, 2, 1))
    await books.storno(opening, date(2026, 2, 1))
    await books.post(PURCHASE, on=date(2026, 3, 10))

    payload = await books.figure()
    assert balance_of(payload, "2611") == (500, 500)
    assert balance_of(payload, "2641") == (120, 40)
    assert payload["settlement_shaped_entries"] == []

  async def test_leaves_an_ib_inside_the_period_out_when_the_periods_earlier_verifikat_are_in_the_books(self, session: AsyncSession) -> None:
    """A räkenskapsår starting 1 May: the year-end roll-forward dates the IB on 1 May, inside Q2, and April's own verifikat
    are in the same books: no double count."""
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    before = await insert_fiscal_period(session, user_id, company_id, name="2025/26", period_start=date(2025, 5, 1), period_end=date(2026, 4, 30))
    after = await insert_fiscal_period(session, user_id, company_id, name="2026/27", period_start=date(2026, 5, 1), period_end=date(2027, 4, 30))
    books = Books(session, CashCompany(user_id, company_id, after, after))
    await books.post([("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)], on=date(2026, 4, 15), fiscal_period_id=before)
    # April's 2611 rolled forward, uncleared at the year end.
    opening = await books.post([("1930", 0, 250), ("2611", 0, 250), ("2099", 500, 0)], "opening_balance", date(2026, 5, 1))
    await books.post([("1930", 625, 0), ("3001", 0, 500), ("2611", 0, 125)], on=date(2026, 6, 10))

    q2 = (date(2026, 4, 1), date(2026, 6, 30))
    payload = await books.figure(*q2)
    assert balance_of(payload, "2611") == (0, 375)
    assert payload["settlement_shaped_entries"] == []
    assert counted(payload) == []

    # Annulled and booked again: the storno follows its IB out as well.
    await books.storno(opening, date(2026, 5, 1))
    again = await books.figure(*q2)
    assert balance_of(again, "2611") == (0, 375)
    assert again["settlement_shaped_entries"] == []

  async def test_reads_an_entry_marked_opening_balance_that_books_a_resultatkonto_as_an_ordinary_verifikat(self, books: Books) -> None:
    # A purchase marked as an opening balance in bank reconciliation: no IB door writes class 3-8, so it is a business event
    # of the period.
    marked = await books.post([("6540", 100, 0), ("2645", 25, 0), ("2614", 0, 25), ("1930", 0, 100)], "opening_balance", START)

    payload = await books.figure()
    assert twins.balances(payload) == {"2645": (25, 0), "2614": (0, 25)}
    assert counted(payload) == []
    assert [line["journal_entry_id"] for line in await books.drill_down(["2645"])] == [marked]

  async def test_nets_an_ordinary_storno_pair_to_zero_both_halves_counted(self, books: Books) -> None:
    await books.storno(await books.post(PURCHASE), date(2026, 2, 20))
    payload = await books.figure()
    assert balance_of(payload, "2641") == (80, 80)
    assert payload["settlement_shaped_entries"] == []

  async def test_still_excludes_a_real_momsredovisning_by_its_2650_shape(self, books: Books) -> None:
    await books.post([("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)])
    await books.post(PURCHASE)
    settlement = await books.post([("2611", 250, 0), ("2641", 0, 80), ("2650", 0, 170)], on=END)

    payload = await books.figure()
    assert balance_of(payload, "2611") == (0, 250)
    assert balance_of(payload, "2641") == (80, 0)
    assert balance_of(payload, "2650") == (0, 0)
    assert twins.shaped(payload) == {settlement}
