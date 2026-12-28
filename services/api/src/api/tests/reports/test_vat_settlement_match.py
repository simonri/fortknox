"""Port of src/lib/reports/__tests__/vat-settlement-match.test.ts: which momsperiod a momsredovisning settles, read by amount (crm#1316),
as the proposal, the momsdeklaration card's status and the booking guard see it. The books are stored verifikat, so the momsredovisning
shapes Accounted's fixtures stated are found by the real totals.

Lines are (account, amount), debit positive. partlySettledRestBooksAlone is web only (apps/web/src/lib/vat/partly-settled-rest.ts, whose own
test has its cases on fixed lines); `books_alone` asks the shape it restates."""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
import structlog
from api.accounts.ops import LedgerOperationContext, OperationOutcome
from api.reports import vat_settlement_match
from api.reports.vat_settlement import (
  RestRow,
  VatSettlementProposal,
  balance_left_to_clear,
  build_vat_settlement_proposal,
  posted_vat_settlements,
  rest_left_to_clear,
  vat_settlement_booking_status,
)
from api.reports.vat_settlement_account_drift import SettlementEntryRow, settlement_account_drift
from api.reports.vat_settlement_booking import book_vat_settlement
from api.tests.reports.conftest import Books
from api.tests.reports.test_vat_settlement import PAYABLE, REFUND, ROUNDING, d, lines
from api.tests.reports.test_vat_settlement import empty as empty
from api.vat.voucher_vat_impact import momsredovisning_shape_of_lines
from sqlalchemy import text

type Line = tuple[Any, ...]

SETTLEMENT, CLAIM = "Redovisningskonto för moms", "Momsfordran"
APP = {"source_type": "vat_settlement", "description": "Momsredovisning Kvartal 3 2026"}
IB = {"source_type": "opening_balance", "description": "Ingående balans"}
Q3 = ("quarterly", 2026, 3)

_numbers = count(1)


@dataclass(frozen=True)
class Entry:
  """A verifikat, booked only in the ledgers it is given to."""

  day: str
  lines: Sequence[Line]
  columns: dict[str, Any] = field(default_factory=dict)
  id: str = field(default_factory=lambda: str(uuid4()))
  number: int = field(default_factory=lambda: 100 + next(_numbers))


def entry(day: str, *lines: Line, **columns: Any) -> Entry:
  number = columns.pop("voucher_number", None)
  made = Entry(day, lines, columns)
  return replace(made, number=number) if number else made


@dataclass(frozen=True)
class Year:
  start: str
  end: str
  closed: bool = False
  opening: Entry | None = None


YEAR_2026 = [Year("2026-01-01", "2026-12-31")]


def calendar_years(closed: Sequence[int], open_: Sequence[int]) -> list[Year]:
  return [*(Year(f"{y}-01-01", f"{y}-12-31", True) for y in closed), *(Year(f"{y}-01-01", f"{y}-12-31") for y in open_)]


@dataclass
class Company:
  books: Books

  async def ledger(self, entries: Sequence[Entry], years: Sequence[Year] = YEAR_2026, locked_through: str | None = None) -> None:
    """Exactly these verifikat and räkenskapsår, whatever an earlier ledger of the test held."""
    session, company = self.books.session, {"c": self.books.company_id}
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(text("DELETE FROM journal_entry_lines WHERE journal_entry_id IN (SELECT id FROM journal_entries WHERE company_id = :c)"), company)
    for table in ("journal_entries", "fiscal_periods"):
      await session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), company)
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    await self.books.settings(accounting_method="accrual", bookkeeping_locked_through=locked_through)
    periods = {}
    for year in years:
      at = f"{int(year.end[:4]) + 1}-09-01T00:00:00+00:00" if year.closed else None
      opening = year.opening.id if year.opening else None
      stated = {"is_closed": year.closed, "locked_at": at, "closed_at": at, "opening_balance_entry_id": opening}
      periods[year.start, year.end] = await self.books.insert("fiscal_periods", name=year.start, period_start=year.start, period_end=year.end, **stated)
    for e in entries:
      [period] = [id_ for (start, end), id_ in periods.items() if start <= e.day <= end]
      amounts = [(account, max(d(str(a)), Decimal(0)), max(-d(str(a)), Decimal(0))) for account, a in e.lines]
      await self.books.verifikat(e.day, *amounts, **{"id": e.id, "voucher_number": e.number, "fiscal_period_id": period, **e.columns})

  async def propose(
    self, entries: Sequence[Entry], years: Sequence[Year] = YEAR_2026, period: tuple[Any, int, int] = Q3, locked_through: str | None = None
  ) -> VatSettlementProposal:
    await self.ledger(entries, years, locked_through)
    return await self.proposal(period)

  async def proposal(self, period: tuple[Any, int, int] = Q3) -> VatSettlementProposal:
    """Of the ledger as it stands."""
    return await build_vat_settlement_proposal(self.books.session, self.books.company_id, *period)

  async def book(self, period: tuple[Any, int, int] = Q3) -> OperationOutcome:
    """A dry run of the booking on the ledger as it stands."""
    ctx = LedgerOperationContext(self.books.session, self.books.company_id, structlog.get_logger("test"), self.books.user_id)
    asked: Any = dict(zip(("period_type", "year", "period"), period, strict=True))
    return await book_vat_settlement(ctx, asked, dry_run=True)

  async def refused(self, period: tuple[Any, int, int] = Q3) -> dict[str, Any]:
    """The refusal of a second booking: what it names."""
    outcome = await self.book(period)
    assert (outcome.ok, outcome.code) == (False, "VAT_SETTLEMENT_ALREADY_BOOKED"), outcome
    details: dict[str, Any] = outcome.details
    return details

  async def bookable(self, period: tuple[Any, int, int] = Q3) -> bool:
    outcome = await self.book(period)
    return outcome.ok and outcome.dry_run


@pytest_asyncio.fixture
async def company(empty: Books) -> Company:
  return Company(empty)


def ids(proposal: VatSettlementProposal) -> list[str]:
  return [e["id"] for e in proposal["existing_entries"]]


def ids_of(*entries: Entry) -> list[str]:
  return sorted(e.id for e in entries)


def status(proposal: VatSettlementProposal) -> str:
  return vat_settlement_booking_status(proposal["existing_entries"])


def as_lines(proposal: VatSettlementProposal) -> list[Line]:
  return [line[:2] for line in lines(proposal)]


def on_account(booked: Sequence[Line], account: str) -> Decimal:
  return sum((d(str(amount)) for number, amount in booked if number == account), Decimal(0))


def net_after(*booked: Sequence[Line]) -> tuple[Decimal, Decimal]:
  """What the lines leave on 2650 (att betala) and on 1650 (att återfå)."""
  together = [line for part in booked for line in part]
  return -on_account(together, "2650"), on_account(together, "1650")


def position(accounts: tuple[Decimal, Decimal]) -> Decimal:
  """What 2650 and 1650 hold together: owed to Skatteverket, less what it owes back."""
  return accounts[0] - accounts[1]


def skv_row(amount: int, account: str) -> list[Line]:
  """A skattekonto row booked against `account`: positive, Skatteverket pays out; negative, it charges."""
  return [("1630", amount), (account, -amount)]


def after_rows(booked: Sequence[Line], amounts: Sequence[int]) -> list[Line]:
  """Skatteverket's rows, in order, on top of the books, as the skattekonto booking's moms rule books them: a refund on 1650 only when
  1650 holds exactly that claim."""
  every = list(booked)
  for amount in amounts:
    every += skv_row(amount, "1650" if amount > 0 and net_after(every)[1] == amount else "2650")
  return every


def shape_of(booked: Sequence[Line]) -> str | None:
  impact: Any = [{"account_number": account, "debit_amount": max(amount, 0), "credit_amount": max(-amount, 0)} for account, amount in booked]
  return momsredovisning_shape_of_lines(impact, ["1630"])


def books_alone(proposal: VatSettlementProposal) -> bool:
  return proposal["entry_date_reason"] is None and shape_of(as_lines(proposal)) == "net_account_shape"


def rest_entry(proposal: VatSettlementProposal) -> Entry:
  """The rest booked as a verifikat of its own on the period's last day."""
  assert shape_of(as_lines(proposal)) == "net_account_shape"
  return entry("2026-09-30", *as_lines(proposal), description="Moms kvar Q3")


@pytest.mark.asyncio
class TestHelarsmomsSettledStraightAgainstTheSkattekonto:
  """crm#1316: 2024's 69 950 + 1 225 output VAT, settled 2025-08-18 against 1630 on the day Skatteverket debited it; 2025's 18 750,
  settled on 2025-12-31 against 2650. Both years closed."""

  SALE_2024 = entry("2024-06-30", ("1930", 357_125), ("2610", -69_950), ("2611", -1_225), ("3001", -285_950))
  SETTLED_2024 = entry("2025-08-18", ("2610", 69_950), ("2611", 1_225), ("1630", -71_175), voucher_number=13, description="Moms 2024", source_type="import")
  SALE_2025 = entry("2025-05-31", ("1930", 93_750), ("2610", -18_750), ("3001", -75_000))
  SETTLED_2025 = entry("2025-12-31", ("2610", 18_750), ("2650", -18_750), voucher_number=20, description="Momsredovisning 2025", source_type="import")
  ENTRIES = (SALE_2024, SETTLED_2024, SALE_2025, SETTLED_2025)
  YEARS = calendar_years([2024, 2025], [2026])
  Y2024, Y2025 = ("yearly", 2024, 1), ("yearly", 2025, 1)

  async def test_names_the_late_verifikat_as_the_periods_settlement(self, company: Company) -> None:
    proposal = await company.propose(self.ENTRIES, self.YEARS, self.Y2024)
    assert (proposal["entry_date"], proposal["filed_net"]) == ("2026-01-01", 71_175)
    [found] = proposal["existing_entries"]
    assert (found["id"], found["status"], found["entry_date"], found["voucher_number"]) == (self.SETTLED_2024.id, "posted", "2025-08-18", 13)
    assert found["late_settlement"] == {"cleared": 71_175, "net": 71_175, "via": "tax_account"}
    assert status(proposal) == "booked"

  async def test_refuses_to_book_the_period_a_second_time_naming_the_verifikat(self, company: Company) -> None:
    await company.ledger(self.ENTRIES, self.YEARS)
    details = await company.refused(self.Y2024)
    named = {"journal_entry_id": self.SETTLED_2024.id, "voucher_series": "A", "voucher_number": 13, "entry_date": "2025-08-18"}
    assert {key: details[key] for key in named} == named

  async def test_does_not_count_the_earlier_years_settlement_as_the_next_years_own(self, company: Company) -> None:
    proposal = await company.propose(self.ENTRIES, self.YEARS, self.Y2025)
    assert ids(proposal) == [self.SETTLED_2025.id]
    assert "late_settlement" not in proposal["existing_entries"][0]

  async def test_leaves_the_next_year_bookable_while_its_own_settlement_is_missing(self, company: Company) -> None:
    proposal = await company.propose(self.ENTRIES[:3], self.YEARS, self.Y2025)
    assert (proposal["existing_entries"], status(proposal)) == ([], "none")
    assert await company.bookable(self.Y2025)


@pytest.mark.asyncio
class TestHelarsmomsRefundSettledAfterAClosedBrokenYear:
  """Räkenskapsår 2025-10-19..2026-09-30 (closed, locked through its end) with a refund of 6 140,10; the opening balance carries the 26xx
  balances into the next year, where the refund is settled to 1650 on 2026-10-11."""

  YEARS = (Year("2025-10-19", "2026-09-30", closed=True), Year("2026-10-01", "2027-09-30"))
  PURCHASES = entry(
    "2026-03-31", ("1930", "1153.86"), ("2611", "-1153.86"), ("2641", "7293.96"), ("2645", "4127.38"), ("2614", "-4127.38"), ("1930", "-7293.96")
  )
  OPENING = entry("2026-10-01", ("2641", "7293.96"), ("2645", "4127.38"), ("2611", "-1153.86"), ("2614", "-4127.38"), ("1930", "-6140.1"), **IB)
  REFUND = entry(
    "2026-10-11",
    ("2611", "1153.86"),
    ("2614", "4127.38"),
    ("2641", "-7293.96"),
    ("2645", "-4127.38"),
    ("1650", 6_140),
    ("3740", "0.1"),
    voucher_number=6,
    description="Momsredovisning",
  )
  ENTRIES = (PURCHASES, OPENING, REFUND)

  async def test_names_the_refund_as_the_closed_years_settlement_and_refuses_a_second_one(self, company: Company) -> None:
    asked = ("yearly", 2026, 1)
    proposal = await company.propose(self.ENTRIES, self.YEARS, asked, locked_through="2026-09-30")
    assert (proposal["period"]["start"], proposal["period"]["end"]) == ("2025-10-19", "2026-09-30")
    assert proposal["entry_date"] == "2026-10-01"
    assert proposal["filed_net"] < 0
    [found] = proposal["existing_entries"]
    assert (found["id"], found["entry_date"]) == (self.REFUND.id, "2026-10-11")
    assert (found["late_settlement"]["cleared"], found["late_settlement"]["via"]) == (d("-6140.1"), "net_account")
    assert (await company.refused(asked))["journal_entry_id"] == self.REFUND.id

  async def test_leaves_the_next_year_ungated(self, company: Company) -> None:
    """crm#1333: the opening balance carries the closed year's VAT, which that year's declaration already holds."""
    proposal = await company.propose(self.ENTRIES, self.YEARS, ("yearly", 2027, 1), locked_through="2026-09-30")
    assert (proposal["filed_net"], proposal["existing_entries"]) == (0, [])


def quarter_sale(day: str) -> Entry:
  """2611 1 250 and 2641 100: ruta 49 1 150."""
  return entry(day, ("1930", 1_150), ("2641", 100), ("2611", -1_250))


def quarter_settlement(day: str, **columns: Any) -> Entry:
  return entry(day, ("2611", 1_250), ("2641", -100), ("2650", -1_150), **columns)


@pytest.mark.asyncio
class TestQuarterlyMomsredovisning:
  Q1, Q2 = ("quarterly", 2026, 1), ("quarterly", 2026, 2)

  async def test_is_unchanged_for_a_settlement_booked_on_the_periods_last_day(self, company: Company) -> None:
    settled = quarter_settlement("2026-03-31", source_type="vat_settlement", description="Momsredovisning Kvartal 1 2026")
    q1 = await company.propose([quarter_sale("2026-02-15"), settled, quarter_sale("2026-05-15")], period=self.Q1)
    [found] = q1["existing_entries"]
    assert (found["id"], found["status"], found["entry_date"], found["source_type"]) == (settled.id, "posted", "2026-03-31", "vat_settlement")
    assert "late_settlement" not in found
    q2 = await company.proposal(self.Q2)
    assert (q2["existing_entries"], q2["filed_net"]) == ([], 1_150)
    assert await company.bookable(self.Q2)

  async def test_moves_a_settlement_booked_on_the_filing_day_to_the_quarter_it_settles(self, company: Company) -> None:
    settled = quarter_settlement("2026-05-12", description="Moms Q1")
    q1 = await company.propose([quarter_sale("2026-02-15"), settled, entry("2026-05-15", ("1930", 2_000), ("2611", -2_000))], period=self.Q1)
    [found] = q1["existing_entries"]
    assert (found["id"], found["late_settlement"]) == (settled.id, {"cleared": 1_150, "net": 1_150, "via": "net_account"})
    assert (await company.proposal(self.Q2))["existing_entries"] == []

  @pytest.mark.parametrize(
    "settled_on",
    [pytest.param("2026-06-30", id="the next quarter's own"), pytest.param("2026-08-12", id="late, with a quarter between with the same VAT")],
  )
  async def test_never_takes_a_later_quarters_settlement_for_a_quarter_with_the_same_vat(self, company: Company, settled_on: str) -> None:
    settled = quarter_settlement(settled_on)
    q1 = await company.propose([quarter_sale("2026-02-15"), quarter_sale("2026-05-15"), settled], period=self.Q1)
    assert q1["existing_entries"] == []
    assert ids(await company.proposal(self.Q2)) == [settled.id]

  async def test_never_takes_a_settlement_that_clears_its_own_quarter_beside_an_opening_balance_counted_in_it(self, company: Company) -> None:
    """Not in the original suite. Q2's IB carries April, which Q2's declaration counts; the verifikat clears the rest of Q2, 1 150 as Q1."""
    opening = entry("2026-05-01", ("1930", 300), ("2611", -300), **IB)
    settled = quarter_settlement("2026-06-30")
    q1 = await company.propose([quarter_sale("2026-02-15"), opening, quarter_sale("2026-05-15"), settled], period=self.Q1)
    assert q1["existing_entries"] == []
    assert (await company.proposal(self.Q2))["filed_net"] == 1_450

  async def test_keeps_a_quarters_own_settlement_when_it_no_longer_clears_it_exactly(self, company: Company) -> None:
    # Q2's settlement cleared 1 150; an invoice dated in Q2 was added after it. Q1 (also 1 150) has its own.
    settled = quarter_settlement("2026-06-30")
    late = entry("2026-06-20", ("1930", 400), ("2611", -400))
    entries = [quarter_sale("2026-02-15"), quarter_settlement("2026-03-31"), quarter_sale("2026-05-15"), settled, late]
    assert ids(await company.propose(entries, period=self.Q2)) == [settled.id]
    await company.refused(self.Q2)


@pytest.mark.asyncio
class TestAnOpeningBalanceInAQuarterlyMomsredovisning:
  """crm#1333. A migration mid-year: the opening balance carries January's VAT (2611 500, 2641 40), whose verifikat are not in the books."""

  MARCH = quarter_sale("2026-03-10")
  # A räkenskapsår starting 1 February rolls its IB forward from the books, which also hold January's own verifikat.
  JANUARY = entry("2026-01-20", ("1930", 460), ("2641", 40), ("2611", -500))

  @pytest.mark.parametrize(
    ("day", "in_the_books", "filed_net"),
    [
      pytest.param("2026-02-01", (), 1_610, id="inside the quarter: it carries the quarter's own days"),
      pytest.param("2026-01-01", (), 1_150, id="on the quarter's first day: it carries only earlier quarters"),
      pytest.param("2026-02-01", (JANUARY,), 1_610, id="the quarter's earlier days are in the books: no double count"),
    ],
  )
  async def test_is_settled_with_the_quarter_when_it_carries_its_days(self, company: Company, day: str, in_the_books: Sequence[Entry], filed_net: int) -> None:
    opening = entry(day, ("2641", 40), ("1930", 460), ("2611", -500), source_type="opening_balance")
    proposal = await company.propose([*in_the_books, opening, self.MARCH], period=("quarterly", 2026, 1))
    assert proposal["filed_net"] == filed_net


@pytest.mark.asyncio
class TestACorrectionOfAnOlderPeriodSettledInsideAQuarter:
  """crm#1755: the earlier year's declaration left out 80 of output VAT 6 %, which the opening balance carries on 2631. Q1 and Q2 are settled
  on their last day. The corrected declaration's difference is settled against the skattekonto on 9 September, inside Q3 (2631 against 1630,
  no 2650)."""

  OPENING = entry("2026-01-01", ("1930", 80), ("2631", -80), **IB)
  YEARS = (Year("2026-01-01", "2026-12-31", opening=OPENING),)
  Q1 = (quarter_sale("2026-02-15"), quarter_settlement("2026-03-31", description="Momsredovisning"))
  Q2 = (quarter_sale("2026-05-15"), quarter_settlement("2026-06-30", description="Momsredovisning"))
  # 2611 2 000, 2631 300, 2641 400: ruta 49 1 900.
  Q3_SALE = entry("2026-08-15", ("1930", 1_900), ("2641", 400), ("2611", -2_000), ("2631", -300))
  CORRECTION = entry("2026-09-09", ("2631", 80), ("1630", -80), description="Rättad moms tidigare period")
  BASE = (OPENING, *Q1, *Q2, Q3_SALE)

  @staticmethod
  def own(net_account: str) -> Entry:
    """Q3's own momsredovisning."""
    return entry("2026-09-30", ("2611", 2_000), ("2631", 300), ("2641", -400), (net_account, -1_900), description="Momsredovisning Q3")

  async def test_leaves_the_quarter_bookable(self, company: Company) -> None:
    """The difference clears what the books carried in, none of the quarter's own VAT."""
    proposal = await company.propose([*self.BASE, self.CORRECTION], self.YEARS)
    assert (proposal["existing_entries"], status(proposal)) == ([], "none")
    # The proposal clears the quarter's own 2631, not what the correction moved.
    assert ("2631", 300) in lines(proposal)
    assert proposal["filed_net"] == 1_900
    assert await company.bookable()

  async def test_names_the_quarters_own_momsredovisning_not_the_difference_once_it_is_booked(self, company: Company) -> None:
    own = self.own("2650")
    assert ids(await company.propose([*self.BASE, self.CORRECTION, own], self.YEARS)) == [own.id]
    assert (await company.refused())["journal_entry_id"] == own.id

  async def test_also_when_the_previous_quarters_is_booked_on_its_filing_day_inside_the_quarter(self, company: Company) -> None:
    # Q2 holds 60 of 2631 too and is settled on 17 August: the books carry 140 into Q3 on 2631, of which Q2's own settlement clears 60.
    sale = entry("2026-05-15", ("1930", 1_210), ("2641", 100), ("2611", -1_250), ("2631", -60))
    settled = entry("2026-08-17", ("2611", 1_250), ("2631", 60), ("2641", -100), ("2650", -1_210), description="Moms Q2")
    proposal = await company.propose([self.OPENING, *self.Q1, sale, settled, self.Q3_SALE, self.CORRECTION], self.YEARS)
    assert proposal["existing_entries"] == []
    [found] = (await company.proposal(("quarterly", 2026, 2)))["existing_entries"]
    assert (found["id"], found["late_settlement"]["cleared"]) == (settled.id, 1_210)

  async def test_keeps_gating_when_the_verifikat_clears_neither_the_quarter_nor_exactly_what_was_carried_in(self, company: Company) -> None:
    partial = entry("2026-09-09", ("2631", 50), ("1630", -50))
    assert ids(await company.propose([*self.BASE, partial], self.YEARS)) == [partial.id]

  async def test_keeps_the_quarters_own_when_the_quarter_before_with_the_same_vat_is_unsettled(self, company: Company) -> None:
    # What the books carry into Q3 on 2611 and 2641 equals Q3's own VAT: the verifikat clears Q3 in full, so it is Q3's.
    own = quarter_settlement("2026-09-30")
    assert ids(await company.propose([self.OPENING, *self.Q1, self.Q2[0], quarter_sale("2026-08-15"), own], self.YEARS)) == [own.id]

  async def test_still_gates_a_momsredovisning_booked_straight_against_the_skattekonto(self, company: Company) -> None:
    """#984."""
    own = self.own("1630")
    assert ids(await company.propose([*self.BASE, own], self.YEARS)) == [own.id]
    assert (await company.refused())["journal_entry_id"] == own.id

  async def test_still_gates_one_that_no_longer_clears_any_account_in_full(self, company: Company) -> None:
    """A verifikat was added on every account it cleared."""
    own = self.own("1630")
    added = entry("2026-09-20", ("1930", 480), ("2641", 50), ("2611", -500), ("2631", -30))
    assert ids(await company.propose([*self.BASE, own, added], self.YEARS)) == [own.id]

  async def test_still_gates_a_momsredovisning_split_in_two_verifikat(self, company: Company) -> None:
    output = entry("2026-09-30", ("2611", 2_000), ("2631", 300), ("1630", -2_300), description="Utgående moms Q3")
    input_ = entry("2026-09-30", ("1630", 400), ("2641", -400), description="Ingående moms Q3")
    assert sorted(ids(await company.propose([*self.BASE, output, input_], self.YEARS))) == ids_of(output, input_)
    await company.refused()

  async def test_still_gates_a_quarter_settled_month_by_month(self, company: Company) -> None:
    sales, settled = [], []
    for month, vat in (("07", 600), ("08", 700), ("09", 700)):
      sales.append(entry(f"2026-{month}-10", ("1930", vat * 5), ("2611", -vat), ("3001", -vat * 4)))
      settled.append(entry(f"2026-{month}-28", ("2611", vat), ("2650", -vat), description="Momsredovisning månad"))
    proposal = await company.propose([self.OPENING, *self.Q1, *self.Q2, *sales, *settled], self.YEARS)
    assert sorted(ids(proposal)) == ids_of(*settled)
    assert status(proposal) == "booked"

  async def test_never_counts_the_payment_of_the_net_on_2650_as_the_quarters_momsredovisning(self, company: Company) -> None:
    # Q2's net paid to the skattekonto in August: 2650 against 1630 has no declaration account, though it clears 2650.
    transfer = entry("2026-08-10", ("1630", 1_150), ("1930", -1_150))
    paid = entry("2026-08-12", ("2650", 1_150), ("1630", -1_150), description="Moms Q2 betald")
    proposal = await company.propose([*self.BASE, transfer, paid], self.YEARS)
    assert (proposal["existing_entries"], proposal["filed_net"]) == ([], 1_900)
    assert await company.bookable()


@pytest.mark.asyncio
class TestAMomsredovisningThatClearedOnlyPartOfThePeriod:
  """crm#1855: the books carry 600 of input VAT on 2641 into Q3, which adds 70 of its own and a reverse-charge purchase (2645 against 2614,
  500.50). A settlement that came with an import, dated 31 August, clears all of 2641 to 1650 and nothing else."""

  OPENING = entry("2026-01-01", ("2641", 600), ("1930", -600), **IB)
  YEARS = (Year("2026-01-01", "2026-12-31", opening=OPENING),)
  PERIOD = (OPENING, entry("2026-07-02", ("2641", 70), ("1930", -70)), entry("2026-09-15", ("2645", "500.5"), ("2614", "-500.5")))
  IMPORTED = entry("2026-08-31", ("1650", 670), ("2641", -670), description="Omföring moms", source_type="import")
  FULL_LINES = (("2614", "500.5"), ("1650", 70), ("2641", -70), ("2645", "-500.5"))
  FULL = entry("2026-09-30", *FULL_LINES, description="Momsredovisning Q3")
  SALE = entry("2026-09-20", ("1930", "400.4"), ("2611", "-400.4"))

  async def test_proposes_only_what_is_left_on_the_accounts(self, company: Company) -> None:
    proposal = await company.propose([*self.PERIOD, self.IMPORTED], self.YEARS)
    assert (proposal["filed_net"], proposal["partly_settled"]) == (-70, True)
    # 2641 is at zero in the books: no line for it, and no 1650 line, the 70 is already there.
    assert lines(proposal) == [("2614", d("500.5")), ("2645", d("-500.5"))]
    assert (proposal["rounding_amount"], proposal["is_empty"]) == (0, False)

  async def test_still_names_the_settlement_and_refuses_a_second_booking(self, company: Company) -> None:
    """#984."""
    proposal = await company.propose([*self.PERIOD, self.IMPORTED], self.YEARS)
    assert (ids(proposal), status(proposal)) == ([self.IMPORTED.id], "booked")
    assert (await company.refused())["journal_entry_id"] == self.IMPORTED.id

  async def test_is_the_full_period_while_no_momsredovisning_is_posted_and_reads_no_settlement_lines(
    self, company: Company, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def read(*_: Any, **__: Any) -> Any:
      raise AssertionError("the settlements' lines were read with none posted")

    monkeypatch.setattr(vat_settlement_match, "fetch_entry_lines", read)
    proposal = await company.propose(self.PERIOD, self.YEARS)
    assert (proposal["partly_settled"], proposal["existing_entries"]) == (False, [])
    assert lines(proposal) == [("2614", d("500.5")), ("2641", -70), ("2645", d("-500.5")), ("1650", 70, REFUND)]

  @pytest.mark.parametrize(
    "settled", [pytest.param(FULL, id="cleared in full"), pytest.param(entry("2026-09-30", *FULL_LINES, **APP), id="booked by the app itself")]
  )
  async def test_is_the_full_period_when_the_settlement_cleared_it(self, company: Company, settled: Entry) -> None:
    proposal = await company.propose([*self.PERIOD, settled], self.YEARS)
    assert (proposal["partly_settled"], ids(proposal), status(proposal)) == (False, [settled.id], "booked")
    assert len(proposal["lines"]) == 4
    assert ("2641", -70) in lines(proposal)

  async def test_proposes_the_verifikat_added_after_the_period_was_settled_with_the_net_it_adds(self, company: Company) -> None:
    proposal = await company.propose([*self.PERIOD, self.FULL, self.SALE], self.YEARS)
    # Ruta 49 is now 330 (400.40 less 70, öre dropped); the settlement moved -70 of it.
    assert (proposal["filed_net"], proposal["partly_settled"]) == (330, True)
    # The 400 more to pay first takes back the 70 the settlement put on 1650 (#3646): 2650 C 400 beside 1650 D 70 would never clear.
    assert lines(proposal) == [("2611", d("400.4")), ("1650", -70, CLAIM), ("2650", -330, SETTLEMENT), ("3740", d("-0.4"), ROUNDING)]
    assert status(proposal) == "booked"
    # Booked with the settlement, the two end where one momsredovisning for the whole quarter puts them.
    once = await company.propose([*self.PERIOD, self.SALE], self.YEARS)
    assert net_after(self.FULL.lines, as_lines(proposal)) == net_after(as_lines(once)) == (330, 0)

  async def test_moves_the_claim_on_1650_to_2650_with_a_net_to_get_back(self, company: Company) -> None:
    """So one refund clears it."""
    added = entry("2026-09-20", ("5010", 120), ("2641", 30), ("1930", -150))
    proposal = await company.propose([*self.PERIOD, self.FULL, added], self.YEARS)
    assert proposal["filed_net"] == -100
    assert lines(proposal) == [("2641", -30), ("1650", -70, CLAIM), ("2650", 100, SETTLEMENT)]
    assert net_after(self.FULL.lines, as_lines(proposal)) == (-100, 0)

  async def test_moves_the_whole_claim_on_1650_the_balance_carried_in_included(self, company: Company) -> None:
    """#3646. The import's settlement put 670 on 1650: Q3's 70 and the 600 carried in. Then a sale with 400.40: ruta 49 is 330."""
    entries = [*self.PERIOD, self.IMPORTED, self.SALE]
    proposal = await company.propose(entries, self.YEARS)
    assert (proposal["filed_net"], proposal["partly_settled"]) == (330, True)
    assert lines(proposal) == [
      ("2611", d("400.4")),
      ("2614", d("500.5")),
      ("2645", d("-500.5")),
      ("1650", -670, CLAIM),
      ("2650", 270, SETTLEMENT),
      ("3740", d("-0.4"), ROUNDING),
    ]
    # One account holds the position, 270 to get back: the rest books no debt beside a claim.
    assert net_after(self.IMPORTED.lines, as_lines(proposal)) == (-270, 0)
    # Whether the 600 is still owed or was paid out long ago, Q3's charge of 330 then leaves both accounts on nothing.
    assert net_after(self.IMPORTED.lines, as_lines(proposal), skv_row(-330, "2650"), skv_row(600, "2650")) == (0, 0)
    # Booked alone, the period reads settled and ruta 49 is still 330.
    assert books_alone(proposal)
    settled = await company.propose([*entries, rest_entry(proposal)], self.YEARS)
    assert (settled["partly_settled"], settled["filed_net"]) == (False, 330)

  async def test_leaves_the_ore_of_a_balance_carried_in_out_of_the_net(self, company: Company) -> None:
    """Q2's 100.30 of input VAT was never settled. Q3's own momsredovisning cleared it with Q3's sale: 2650 C 399, the 0.70 on 3740. Then
    100 more of output VAT: ruta 49 goes from 500 to 600, and 2650 stays in whole kronor."""
    q2 = entry("2026-05-10", ("5010", "401.2"), ("2641", "100.3"), ("2440", "-501.5"))
    sold = entry("2026-07-15", ("1930", 2_500), ("3001", -2_000), ("2611", -500))
    manual = entry("2026-09-30", ("2611", 500), ("2641", "-100.3"), ("2650", -399), ("3740", "-0.7"), **APP)
    more = entry("2026-09-20", ("1930", 500), ("3001", -400), ("2611", -100))
    proposal = await company.propose([self.OPENING, q2, sold, manual, more], self.YEARS)
    assert proposal["filed_net"] == 600
    assert lines(proposal) == [("2611", 100), ("2650", -100, SETTLEMENT)]
    assert net_after(manual.lines, as_lines(proposal)) == (499, 0)


def purchase(day: str, vat: int) -> Entry:
  return entry(day, ("5010", vat * 4), ("2641", vat), ("2440", -vat * 5))


def supplier_credit(vat: int, account: str = "2641") -> Entry:
  """A supplier's credit note taking `vat` of input VAT back, dated after the period was settled."""
  return entry("2026-09-25", ("2440", vat * 5), ("5010", -vat * 4), (account, -vat))


def settled_claim(vat: int) -> Entry:
  return entry("2026-09-30", ("2641", -vat), ("1650", vat), **APP)


def late_sale(vat: int) -> Entry:
  return entry("2026-09-25", ("1930", vat * 5), ("3001", -vat * 4), ("2611", -vat))


@pytest.mark.asyncio
class TestARefundPeriodWhoseRestComesBeforeOrAfterItsDeclarationIsFiled:
  """#3646: Q3 2026 with input VAT only, settled by the app to 1650. Skatteverket's rows are booked as the moms rule books them (after_rows).
  Each case runs both orders: the declaration filed before the late verifikat (the filed claim is paid out, then the correction), and after
  it (one refund or charge for the whole)."""

  REFUNDED = entry("2026-10-12", *skv_row(100, "1650"), description="Moms juli-sept 2026")

  @pytest.mark.parametrize(
    ("claim", "late", "filed_net", "rest", "filed_after", "filed_before"),
    [
      pytest.param(100, late_sale(250), 150, [("2611", 250), ("1650", -100, CLAIM), ("2650", -150, SETTLEMENT)], [-150], [100, -250], id="a net to pay"),
      pytest.param(
        300, late_sale(100), -200, [("2611", 100), ("1650", -300, CLAIM), ("2650", 200, SETTLEMENT)], [200], [300, -100], id="a refund still to come"
      ),
      # Adding to 1650 instead (1650 D 30) left 2650 C 100 beside 1650 D 100 when 130 came at once.
      pytest.param(
        100, purchase("2026-09-25", 30), -130, [("2641", -30), ("1650", -100, CLAIM), ("2650", 130, SETTLEMENT)], [130], [100, 30], id="more to get back"
      ),
      # #3624: what the momsredovisning cleared past the claim a supplier's credit note left is taken back.
      pytest.param(300, supplier_credit(100), -200, [("2641", 100), ("1650", -300, CLAIM), ("2650", 200, SETTLEMENT)], [200], [300, -100], id="a credit note"),
      # 2641 is C 100: the claim and the rest are taken back.
      pytest.param(
        300,
        supplier_credit(400),
        100,
        [("2641", 400), ("1650", -300, CLAIM), ("2650", -100, SETTLEMENT)],
        [-100],
        [300, -400],
        id="a credit note larger than the claim",
      ),
    ],
  )
  async def test_moves_the_claim_to_2650_so_either_order_clears_it(
    self, company: Company, claim: int, late: Entry, filed_net: int, rest: list[Line], filed_after: list[int], filed_before: list[int]
  ) -> None:
    settled = settled_claim(claim)
    proposal = await company.propose([purchase("2026-07-20", claim), settled, late])
    assert (proposal["filed_net"], proposal["partly_settled"]) == (filed_net, True)
    assert lines(proposal) == rest
    booked = [*settled.lines, *as_lines(proposal)]
    assert net_after(after_rows(booked, filed_after)) == (0, 0)
    assert net_after(after_rows(booked, filed_before)) == (0, 0)
    assert books_alone(proposal)

  async def test_leaves_a_claim_already_paid_out_alone_filing_on_record_or_not(self, company: Company) -> None:
    """Reviews of #3647. Filed at -100; the refund matched 1650 and cleared it."""
    settled = settled_claim(100)
    unmarked = await company.propose([purchase("2026-07-20", 100), settled, self.REFUNDED, late_sale(250)])
    await company.books.insert(
      "deadlines",
      title="Momsdeklaration",
      deadline_type="tax",
      tax_deadline_type="moms_quarterly",
      tax_period="2026-Q3",
      is_completed=True,
      completed_at="2026-11-05T09:00:00+00:00",
      status="confirmed",
      due_date="2026-11-12",
    )
    marked = await company.proposal()
    # The correction on its own.
    assert lines(marked) == lines(unmarked) == [("2611", 250), ("2650", -250, SETTLEMENT)]
    # Skatteverket's decision on the corrected declaration debits 250: nothing is left.
    assert net_after(after_rows([*settled.lines, *self.REFUNDED.lines, *as_lines(marked)], [-250])) == (0, 0)

  async def test_moves_the_claim_beside_another_periods_claim_still_on_1650(self, company: Company) -> None:
    """Review of #3647: Q2's claim of 80 is not paid out yet when Q3's rest is booked; its own refund then matches it."""
    q2_settled = entry("2026-06-30", ("2641", -80), ("1650", 80), source_type="vat_settlement", description="Momsredovisning Kvartal 2 2026")
    settled = settled_claim(100)
    proposal = await company.propose([purchase("2026-05-10", 80), q2_settled, purchase("2026-07-20", 100), settled, late_sale(250)])
    assert lines(proposal) == [("2611", 250), ("1650", -100, CLAIM), ("2650", -150, SETTLEMENT)]
    booked = [*q2_settled.lines, *settled.lines, *as_lines(proposal)]
    # Q3 filed after the sale (150 charged) or before it (100 paid out, 250 charged); Q2's 80 then paid out.
    assert net_after(after_rows(booked, [-150, 80])) == (0, 0)
    assert net_after(after_rows(booked, [100, -250, 80])) == (0, 0)

  async def test_leaves_1650_to_another_periods_claim_once_this_periods_own_was_paid_out(self, company: Company) -> None:
    """Review of #3647: October's own claim of 150 now sits on 1650."""
    settled = settled_claim(100)
    october = entry("2026-10-31", ("2641", -150), ("1650", 150), source_type="vat_settlement", description="Momsredovisning oktober 2026")
    entries = [purchase("2026-07-20", 100), settled, self.REFUNDED, purchase("2026-10-05", 150), october, late_sale(250)]
    proposal = await company.propose(entries)
    # Taking 100 off 1650 would leave 1650 D 50 beside 2650 C 50.
    assert lines(proposal) == [("2611", 250), ("2650", -250, SETTLEMENT)]
    # The correction's 250 charged, then October's 150 paid out against 1650.
    booked = [*settled.lines, *self.REFUNDED.lines, *october.lines, *as_lines(proposal)]
    assert net_after(after_rows(booked, [-250, 150])) == (0, 0)

  async def test_puts_the_rest_of_a_period_settled_straight_against_the_skattekonto_on_2650(self, company: Company) -> None:
    straight = entry("2026-09-30", ("2641", -100), ("1630", 100), **APP)
    proposal = await company.propose([purchase("2026-07-20", 100), straight, purchase("2026-09-25", 30)])
    # Where Skatteverket's refund of the 30 is booked.
    assert lines(proposal) == [("2641", -30), ("2650", 30, SETTLEMENT)]
    assert books_alone(proposal)

  async def test_reads_the_side_of_a_companys_own_momsruta(self, company: Company) -> None:
    """#3624: the company routed its own 2617 to ruta 48; the BAS map does not know it. A supplier's credit note turned it."""
    await company.books.insert(
      "chart_of_accounts",
      account_number="2617",
      account_name="Ingående moms, egen",
      account_class=2,
      account_group="26",
      account_type="liability",
      normal_balance="debit",
      vat_box="48",
    )
    bought = entry("2026-07-20", ("5010", 1_200), ("2617", 300), ("2440", -1_500))
    claimed = entry("2026-09-30", ("2617", -300), ("1650", 300), **APP)
    proposal = await company.propose([bought, claimed, supplier_credit(400, "2617")])
    assert proposal["filed_net"] == 100
    assert lines(proposal) == [("2617", 400), ("1650", -300, CLAIM), ("2650", -100, SETTLEMENT)]


def output_sale(day: str, vat: Any) -> Entry:
  return entry(day, ("1510", d(str(vat)) * 5), ("3001", -d(str(vat)) * 4), ("2611", -d(str(vat))))


@pytest.mark.asyncio
class TestACreditNoteDatedInThePeriodAfterItsMomsredovisning:
  """#3624: Q3 2026, a sale with 500 of output VAT settled by the app on 30 September (2611 against 2650), then a credit note dated 20
  September. The momsredovisning cleared 2611 past the balance the credit note left."""

  SALE = output_sale("2026-07-15", 500)
  SETTLED = entry("2026-09-30", ("2611", 500), ("2650", -500), **APP)
  # Q2's own momsredovisning cleared its 300.40 in whole kronor: 0.40 stays on 2611.
  Q2_LEFT_ORE = (output_sale("2026-05-10", "300.4"), entry("2026-06-30", ("2611", 300), ("2650", -300), description="Moms Q2"))

  @staticmethod
  def credit_note(vat: int) -> Entry:
    return entry("2026-09-20", ("3001", vat * 4), ("2611", vat), ("1510", -vat * 5))

  async def test_takes_back_what_the_momsredovisning_cleared_past_the_balance(self, company: Company) -> None:
    credit = self.credit_note(100)
    entries = [self.SALE, self.SETTLED, credit]
    proposal = await company.propose(entries)
    assert (proposal["filed_net"], proposal["partly_settled"], status(proposal)) == (400, True, "booked")
    rest = as_lines(proposal)
    assert lines(proposal) == [("2611", -100), ("2650", 100, SETTLEMENT)]
    # 2611 then stands at zero, and 2650 holds the 400 one momsredovisning for the quarter puts there.
    assert on_account([*self.SALE.lines, *self.SETTLED.lines, *credit.lines, *rest], "2611") == 0
    once = await company.propose([self.SALE, credit])
    assert net_after(self.SETTLED.lines, rest) == net_after(as_lines(once))
    # Skatteverket charges the 400 the declaration files: nothing is left.
    assert net_after(self.SETTLED.lines, rest, skv_row(-400, "2650")) == (0, 0)
    # Booked alone, the period reads settled and ruta 49 is still 400.
    assert books_alone(proposal)
    after = await company.propose([*entries, rest_entry(proposal)])
    assert (after["partly_settled"], after["filed_net"]) == (False, 400)

  async def test_takes_back_the_whole_momsredovisning_when_the_credit_note_cancelled_the_sale(self, company: Company) -> None:
    entries = [self.SALE, self.SETTLED, self.credit_note(500)]
    proposal = await company.propose(entries)
    # The period has no VAT left to declare, but 2611 is cleared 500 past it.
    assert (proposal["filed_net"], proposal["partly_settled"], proposal["is_empty"]) == (0, True, False)
    assert lines(proposal) == [("2611", -500), ("2650", 500, SETTLEMENT)]
    assert net_after(self.SETTLED.lines, as_lines(proposal)) == (0, 0)
    after = await company.propose([*entries, rest_entry(proposal)])
    assert (after["partly_settled"], after["is_empty"], after["filed_net"]) == (False, True, 0)

  async def test_takes_back_all_of_it_when_only_ore_of_an_earlier_period_stands_on_the_account(self, company: Company) -> None:
    proposal = await company.propose([*self.Q2_LEFT_ORE, self.SALE, self.SETTLED, self.credit_note(100)])
    # No öre line: 2650 holds Q3's 400, and the 0.40 stays where Q2's momsredovisning left it.
    assert lines(proposal) == [("2611", -100), ("2650", 100, SETTLEMENT)]
    assert net_after(self.SETTLED.lines, as_lines(proposal)) == (400, 0)

  async def test_reads_an_opening_balance_the_declaration_leaves_out_as_one_the_momsredovisning_took_too(self, company: Company) -> None:
    # A migration's opening balance dated on Q3's first day carries 80 of output VAT, and Q3's own momsredovisning cleared 580.
    opening = entry("2026-07-01", ("1930", 80), ("2611", -80), **IB)
    swept = entry("2026-09-30", ("2611", 580), ("2650", -580), description="Momsredovisning Q3")
    proposal = await company.propose([opening, self.SALE, swept])
    assert (proposal["filed_net"], proposal["partly_settled"], ids(proposal)) == (500, False, [swept.id])

  async def test_takes_back_both_when_a_credit_note_for_an_earlier_quarters_sale_turns_2611_to_a_debit(self, company: Company) -> None:
    # Q2's sale of 600 was settled on 30 June. Its credit note is dated in Q3, after Q3's own momsredovisning.
    q2 = output_sale("2026-05-10", 600)
    q2_settled = entry("2026-06-30", ("2611", 600), ("2650", -600), source_type="vat_settlement", description="Momsredovisning Kvartal 2 2026")
    credit = self.credit_note(600)
    entries = [q2, q2_settled, self.SALE, self.SETTLED, credit]
    proposal = await company.propose(entries)
    assert (proposal["filed_net"], proposal["partly_settled"]) == (-100, True)
    assert lines(proposal) == [("2611", -600), ("2650", 600, SETTLEMENT)]
    # 2611 then stands at zero and 2650 at the 100 Skatteverket pays back.
    assert on_account([*(line for e in entries for line in e.lines), *as_lines(proposal)], "2611") == 0
    accounts = net_after(self.SETTLED.lines, as_lines(proposal))
    assert accounts == (-100, 0)
    once = await company.propose([q2, q2_settled, self.SALE, credit])
    assert position(accounts) == position(net_after(as_lines(once)))

  async def test_takes_back_what_was_cleared_in_a_period_that_straddles_two_rakenskapsar(self, company: Company) -> None:
    # The second räkenskapsår opens on 1 September with an opening balance carrying July's 2611: the floor 2611 is read from.
    years = [Year("2025-09-01", "2026-08-31"), Year("2026-09-01", "2027-08-31")]
    opening = entry("2026-09-01", ("1510", 2_500), ("2611", -500), ("2099", -2_000), **IB)
    proposal = await company.propose([self.SALE, opening, self.SETTLED, self.credit_note(100)], years)
    assert proposal["filed_net"] == 400
    assert lines(proposal) == [("2611", -100), ("2650", 100, SETTLEMENT)]

  async def test_takes_back_what_its_own_cleared_when_the_previous_quarters_is_dated_inside_it(self, company: Company) -> None:
    on_filing_day = entry("2026-08-12", ("2611", 300), ("2650", -300), description="Moms Q2")
    proposal = await company.propose([output_sale("2026-05-10", 300), on_filing_day, self.SALE, self.SETTLED, self.credit_note(100)])
    assert ids(proposal) == [self.SETTLED.id]
    assert lines(proposal) == [("2611", -100), ("2650", 100, SETTLEMENT)]

  async def test_leaves_ore_the_momsredovisning_swept_from_an_earlier_period_alone(self, company: Company) -> None:
    # Q3's momsredovisning cleared 2611 in full, 500.40, the öre to 3740. Then a purchase: only its 2641 is left.
    swept = entry("2026-09-30", ("2611", "500.4"), ("2650", -500), ("3740", "-0.4"), **APP)
    proposal = await company.propose([*self.Q2_LEFT_ORE, self.SALE, swept, purchase("2026-09-21", 50)])
    assert lines(proposal) == [("2641", -50), ("2650", 50, SETTLEMENT)]

  async def test_stays_the_whole_period_when_one_account_cleared_past_zero_has_a_balance_on_that_side(self, company: Company) -> None:
    # A migration left a stray 2645 D 30. An EU purchase (2614 C 250 / 2645 D 250) is settled with the sale, then credited by 50 on both
    # legs. Taking back 2614 alone, with 2645's excess read as the stray balance, would leave 2650 50 under ruta 49.
    opening = entry("2026-01-01", ("2645", 30), ("2099", -30), **IB)
    eu = entry("2026-07-20", ("4535", 1_000), ("2614", -250), ("2645", 250), ("2440", -1_000))
    both = entry("2026-09-30", ("2611", 500), ("2614", 250), ("2645", -250), ("2650", -500), **APP)
    credit = entry("2026-09-25", ("2440", 200), ("4535", -200), ("2614", 50), ("2645", -50))
    proposal = await company.propose([opening, self.SALE, eu, both, credit], [Year("2026-01-01", "2026-12-31", opening=opening)])
    assert (proposal["filed_net"], proposal["partly_settled"]) == (500, False)
    assert net_after(both.lines) == (500, 0)

  async def test_stays_the_whole_period_when_the_books_carry_a_balance_the_momsredovisning_may_have_taken(self, company: Company) -> None:
    """#3647's review 3, item 4: Q2's 80 of output VAT was never settled. A sweep of 580 less a credit note of 180 has the same amounts, so
    whether Q3's took Q2's 80 cannot be read: nothing is taken back."""
    proposal = await company.propose([output_sale("2026-05-10", 80), self.SALE, self.SETTLED, self.credit_note(100)])
    assert (proposal["partly_settled"], status(proposal)) == (False, "booked")
    assert lines(proposal) == [("2611", 400), ("2650", -400, PAYABLE)]


@pytest.mark.asyncio
class TestASupplierInvoiceDatedInThePeriodAfterItsMomsredovisning:
  """#3570: a sale with 250 of output VAT, settled by the app on 30 September, then a purchase dated 20 September with 250 of input VAT. Ruta
  49 is now 0 and 2641 is not cleared: the Moms page reads partly_settled and these lines to say so."""

  SALE = output_sale("2026-07-15", 250)
  SETTLED = entry("2026-09-30", ("2611", 250), ("2650", -250), **APP)
  INVOICE = purchase("2026-09-20", 250)
  CHARGED = entry("2026-11-12", *skv_row(-250, "2650"), description="Moms juli-sept 2026")
  REST = entry("2026-09-30", ("2641", -250), ("2650", 250), description="Moms kvar Q3")

  async def test_is_fully_booked_before_the_invoice(self, company: Company) -> None:
    proposal = await company.propose([self.SALE, self.SETTLED])
    assert (proposal["partly_settled"], status(proposal)) == (False, "booked")

  async def test_is_partly_settled_after_it_with_the_input_vat_left_as_the_lines_to_book(self, company: Company) -> None:
    proposal = await company.propose([self.SALE, self.SETTLED, self.INVOICE])
    assert (proposal["filed_net"], proposal["partly_settled"], status(proposal)) == (0, True, "booked")
    # crm#2095: the 250 less to pay goes on 2650, where the settlement put its net (#3646). On 1650 it would sit as a claim beside a 250
    # debt on 2650 with ruta 49 at 0, and neither would ever clear.
    assert lines(proposal) == [("2641", -250), ("2650", 250, SETTLEMENT)]
    assert net_after(self.SETTLED.lines, as_lines(proposal)) == (0, 0)
    # The page offers booking them alone, dated the period's last day.
    assert (proposal["entry_date"], proposal["entry_date_reason"]) == ("2026-09-30", None)
    assert shape_of(as_lines(proposal)) == "net_account_shape"
    # Past a lock date they cannot be dated inside the period.
    locked = await company.propose([self.SALE, self.SETTLED, self.INVOICE], locked_through="2026-09-30")
    assert (locked["entry_date_reason"], lines(locked), books_alone(locked)) == ("company_lock_date", lines(proposal), False)

  async def test_proposes_the_same_lines_once_skatteverket_has_charged_the_250(self, company: Company) -> None:
    """crm#2095: 2650 then holds what it pays back."""
    entries = [self.SALE, self.SETTLED, self.CHARGED, self.INVOICE]
    proposal = await company.propose(entries)
    assert lines(proposal) == [("2641", -250), ("2650", 250, SETTLEMENT)]
    charged = (self.SETTLED.lines, self.CHARGED.lines, as_lines(proposal))
    assert net_after(*charged) == (-250, 0)
    assert net_after(*charged, skv_row(250, "2650")) == (0, 0)
    # Booked alone, the period reads settled and ruta 49 is still 0.
    after = await company.propose([*entries, rest_entry(proposal)])
    assert (after["partly_settled"], after["filed_net"]) == (False, 0)

  async def test_offers_only_reversing_when_the_rest_nets_to_zero_as_an_eu_service_purchase_does(self, company: Company) -> None:
    """Posted alone, 26xx lines with no 2650/1650 or skattekonto line are no momsredovisning shape: ruta 30 and ruta 48 would each drop."""
    eu_service = entry("2026-09-20", ("4535", 1_000), ("2614", -250), ("2645", 250), ("2440", -1_000))
    proposal = await company.propose([self.SALE, self.SETTLED, eu_service])
    assert proposal["partly_settled"] is True
    assert lines(proposal) == [("2614", 250), ("2645", -250)]
    assert shape_of(as_lines(proposal)) is None
    assert not books_alone(proposal)

  async def test_leaves_nothing_the_drift_check_would_flag_once_the_lines_are_booked(self, company: Company) -> None:
    """#3646."""
    proposal = await company.propose([self.SALE, self.SETTLED, self.INVOICE])
    rows: list[SettlementEntryRow] = [
      {
        "account_number": account,
        "entry_date": "2026-09-30",
        "debit": max(d(str(amount)), Decimal(0)),
        "credit": max(-d(str(amount)), Decimal(0)),
        "journal_entry_id": f"je-{number}",
        "voucher_label": f"A-{number}",
        "opening_balance": False,
        "cancelled": False,
      }
      for number, booked in enumerate((self.SETTLED.lines, as_lines(proposal)), 1)
      for account, amount in booked
      if account in ("2650", "1650")
    ]
    assert len(rows) == 2
    # Nine months on, long past the deadline Skatteverket nets the period by.
    drift = settlement_account_drift(rows, "2027-06-30", None, lambda label: int(label.removeprefix("A-")))
    assert [(drift[side]["balance"], drift[side]["drift"]) for side in ("payable", "receivable")] == [(0, 0), (0, 0)]  # type: ignore[literal-required]

  async def test_puts_a_purchase_larger_than_the_settled_sale_on_2650_too_paid_or_not(self, company: Company) -> None:
    """#3646: 400 of input VAT after a settlement of 250 to pay."""
    bigger = purchase("2026-09-20", 400)
    proposal = await company.propose([self.SALE, self.SETTLED, bigger])
    assert proposal["filed_net"] == -150
    assert lines(proposal) == [("2641", -400), ("2650", 400, SETTLEMENT)]
    # 2650 then holds the 150 ruta 49 gets back, the net one momsredovisning for the quarter would book.
    accounts = net_after(self.SETTLED.lines, as_lines(proposal))
    assert accounts == (-150, 0)
    once = await company.propose([self.SALE, bigger])
    assert position(accounts) == position(net_after(as_lines(once)))
    # Once Skatteverket has charged the 250, the lines are the same and 2650 holds the 400 it pays back, on one account.
    paid = await company.propose([self.SALE, self.SETTLED, self.CHARGED, bigger])
    assert lines(paid) == lines(proposal)
    assert net_after(self.SETTLED.lines, self.CHARGED.lines, as_lines(paid)) == (-400, 0)

  @pytest.mark.parametrize(("output", "input_", "after"), [("250.4", "250", (0, 0)), ("250.4", "400", (-150, 0)), ("250.7", "100.2", (150, 0))])
  async def test_carries_no_ore_to_2650_that_the_posted_momsredovisning_put_on_3740(
    self, company: Company, output: str, input_: str, after: tuple[int, int]
  ) -> None:
    sale = output_sale("2026-07-15", output)
    bought = entry("2026-09-20", ("5010", d(input_) * 4), ("2641", input_), ("2440", -d(input_) * 5))
    # The app's own momsredovisning of the sale: whole kronor on 2650, the öre on 3740.
    first = await company.propose([sale])
    settled = entry("2026-09-30", *as_lines(first), **APP)
    assert on_account(settled.lines, "3740") != 0
    proposal = await company.propose([sale, settled, bought])
    assert proposal["partly_settled"] is True
    once = as_lines(await company.propose([sale, bought]))
    # Together they hold the net one momsredovisning for the quarter books, all of it on 2650.
    accounts = net_after(settled.lines, as_lines(proposal))
    assert accounts == after
    assert position(accounts) == position(net_after(once))
    assert on_account([*settled.lines, *as_lines(proposal)], "3740") == on_account(once, "3740")

  async def test_carries_no_ore_to_2650_when_a_credit_note_lowered_an_account_the_momsredovisning_cleared(self, company: Company) -> None:
    # 500.40 of output VAT settled by the app in whole kronor, then a credit note (2611 D 100) and a purchase (2641 D 50).
    big = entry("2026-07-15", ("1930", 2_502), ("3001", "-2001.6"), ("2611", "-500.4"))
    settled = entry("2026-09-30", ("2611", "500.4"), ("2650", -500), ("3740", "-0.4"), **APP)
    credit = entry("2026-09-20", ("2611", 100), ("3001", 400), ("1930", -500))
    bought = purchase("2026-09-21", 50)
    proposal = await company.propose([big, settled, credit, bought])
    assert proposal["filed_net"] == 350
    # The momsredovisning cleared 2611 100 past the balance the credit note left, so the rest takes that back (#3624's follow-up).
    assert lines(proposal) == [("2611", -100), ("2641", -50), ("2650", 150, SETTLEMENT)]
    once = as_lines(await company.propose([big, credit, bought]))
    assert net_after(settled.lines, as_lines(proposal)) == net_after(once)
    assert on_account([*settled.lines, *as_lines(proposal)], "3740") == on_account(once, "3740")

  async def test_keeps_a_refund_the_posted_momsredovisning_booked_on_2650_there_paid_out_or_not(self, company: Company) -> None:
    """#3646: 250 to get back, settled against 2650's debit, then 100 more input VAT."""
    on_2650 = entry("2026-09-30", ("2641", -250), ("2650", 250), **APP)
    # Booked on 2650: 1650 held no claim for it to clear.
    paid_out = entry("2026-11-12", *skv_row(250, "2650"), description="Moms juli-sept 2026")
    before, more = purchase("2026-07-15", 250), purchase("2026-09-20", 100)
    unpaid = await company.propose([before, on_2650, more])
    entries = [before, on_2650, paid_out, more]
    paid = await company.propose(entries)
    assert unpaid["filed_net"] == -350
    # Taking the 250 back (2650 C 250 / 1650 D 350) booked, once it was paid out, a 250 debt on 2650 beside a 350 claim on 1650.
    assert lines(unpaid) == lines(paid) == [("2641", -100), ("2650", 100, SETTLEMENT)]
    # 2650 holds what Skatteverket still pays back: the 350 of ruta 49, or the 100 the correction adds once the 250 is paid out.
    assert net_after(on_2650.lines, as_lines(unpaid)) == (-350, 0)
    assert net_after(on_2650.lines, paid_out.lines, as_lines(paid)) == (-100, 0)
    # Booked alone, the period reads settled and ruta 49 is still -350.
    assert books_alone(paid)
    after = await company.propose([*entries, rest_entry(paid)])
    assert (after["partly_settled"], after["filed_net"]) == (False, -350)

  async def test_names_every_posted_momsredovisning(self, company: Company) -> None:
    """#3646: reversing only the first leaves the period booked. The rest was booked alone, then a second purchase came in."""
    second = purchase("2026-09-25", 100)
    before = await company.propose([self.SALE, self.SETTLED, self.INVOICE, self.REST, second])
    assert before["partly_settled"] is True
    posted = posted_vat_settlements(before["existing_entries"])
    assert sorted(e["id"] for e in posted) == ids_of(self.SETTLED, self.REST)
    # The refusal names both too, the latest first as journal_entry_id.
    details = await company.refused()
    named = details["posted_settlements"]
    assert details["journal_entry_id"] == named[0]["journal_entry_id"]
    assert sorted((e["journal_entry_id"], e["voucher_number"]) for e in named) == sorted((e.id, e.number) for e in (self.SETTLED, self.REST))
    # Reversing the one the page used to name alone: the other still gates.
    [original] = [e for e in (self.SETTLED, self.REST) if e.id == posted[0]["id"]]
    [other] = [e for e in (self.SETTLED, self.REST) if e.id != original.id]
    reversed_ = replace(original, columns={**original.columns, "status": "reversed"})
    storno = entry("2026-09-30", *((a, -amount) for a, amount in original.lines), description="Storno", source_type="storno", reverses_id=original.id)
    after = await company.propose([self.SALE, self.INVOICE, second, reversed_, other, storno])
    assert status(after) == "booked"
    assert [e["id"] for e in posted_vat_settlements(after["existing_entries"])] == [other.id]

  async def test_is_fully_booked_again_once_those_lines_are_posted_as_a_verifikat_of_their_own(self, company: Company) -> None:
    proposal = await company.propose([self.SALE, self.SETTLED, self.INVOICE, self.REST])
    assert proposal["partly_settled"] is False
    assert sorted(ids(proposal)) == ids_of(self.SETTLED, self.REST)

  async def test_still_sees_a_posted_momsredovisning_behind_more_than_twenty_later_drafts(self, company: Company) -> None:
    early = entry("2026-09-01", ("2611", 250), ("2650", -250), **APP)
    drafts = [entry(str(date(2026, 9, 2) + timedelta(days=i)), ("2611", 250), ("2650", -250), status="draft", **APP) for i in range(21)]
    proposal = await company.propose([self.SALE, early, *drafts])
    assert status(proposal) == "booked"
    assert [e["id"] for e in posted_vat_settlements(proposal["existing_entries"])] == [early.id]
    assert len([e for e in proposal["existing_entries"] if e["status"] == "draft"]) == 5


@pytest.mark.parametrize(
  ("cleared", "net", "filed_net", "settles"),
  [
    pytest.param("1150.4", "1150", "1150", True, id="the net as filed"),
    pytest.param("1150.4", "1150.4", "1150", True, id="the net at öre"),
    pytest.param("1250", "1150", "1150", False, id="other balances cleared"),
    pytest.param("1150.4", "1250", "1150", False, id="another net moved"),
    pytest.param("1150.4", "1150", "0", False, id="nothing to file"),
  ],
)
def test_settles_a_period_by_what_it_clears_and_the_net_it_moves(cleared: str, net: str, filed_net: str, settles: bool) -> None:
  """Not in the original suite."""
  verifikat: Any = {"cleared": d(cleared), "net": d(net)}
  assert vat_settlement_match.settles_period(verifikat, {"cleared": d("1150.4"), "filed_net": d(filed_net)}) is settles


class TestTheShapeOfARestOnFixedLines:
  def test_a_rest_only_on_a_company_mapped_26xx_account_has_none(self) -> None:
    """A company's own 26xx account routed to a ruta (vat_box) is not one of the fixed declaration accounts the shape reads, so posted it
    would count as business."""
    assert shape_of([("2617", 250), ("2650", -250)]) is None
    # With a line on a fixed declaration account as well, it has the shape.
    assert shape_of([("2611", 100), ("2617", 250), ("2650", -350)]) == "net_account_shape"

  def test_the_sides_never_matter(self) -> None:
    """The SQL reads the sides only for a verifikat with a declaration line outside 26xx, and a rest is 26xx, 2650/1650 and 3740."""
    assert shape_of([("2611", d("0.4")), ("2650", 1), ("3740", d("-1.4"))]) == "net_account_shape"


def left(balance: Any, cleared: Any, carried: Any, natural: int = 0) -> Decimal:
  return balance_left_to_clear(d(str(balance)), d(str(cleared)), d(str(carried)), natural)


def rest_row(balance: Any, cleared: Any, carried: Any, natural: int) -> RestRow:
  return {"balance": d(str(balance)), "cleared": d(str(cleared)), "carried": d(str(carried)), "natural": natural}


class TestBalanceLeftToClear:
  def test_takes_what_the_settlements_cleared_off_the_period_balance(self) -> None:
    assert (left(1_650, 1_250, 0), left(-400, -150, 0)) == (400, -250)

  def test_leaves_nothing_when_more_was_cleared_and_the_books_carry_a_balance_on_that_side(self) -> None:
    assert (left(-70, -670, -600), left(300, 380, 80), left(300, 380, 200)) == (0, 0, 0)
    # Past it too: whether it took that balance the amounts cannot say.
    assert left(300, 480, 80) == 0

  def test_takes_back_what_was_cleared_past_the_balance_when_nothing_stands_on_that_side(self) -> None:
    """#3624."""
    assert (left(300, 380, 0), left(-200, -300, 0)) == (-80, 100)
    # Öre left by an earlier momsredovisning in whole kronor is no balance it took.
    assert left(400, 500, "0.4") == -100
    # Nor is a balance on the other side.
    assert left(300, 380, -50) == -80

  def test_also_when_a_later_verifikat_turned_the_balance_read_by_the_side_the_ruta_reads(self) -> None:
    # Output VAT (credit side): cleared 500, then a credit note of 600.
    assert left(-100, 500, 0, 1) == -600
    # Input VAT (debit side): cleared a claim of 300, then 400 credited.
    assert left(100, -300, 0, -1) == 400
    # A balance on that side may be what it took: as before.
    assert left(-100, 500, 600, 1) == -100
    # Without the side, a move against the balance stays a move the wrong way.
    assert left(-100, 500, 0) == -100

  def test_decides_a_rest_together(self) -> None:
    """One account that may have taken a balance on its side keeps every account capped."""
    # 2614 cleared 50 past its balance with nothing on that side, 2645 50 past with 30 standing there.
    assert rest_left_to_clear([rest_row(200, 250, 0, 1), rest_row(-200, -250, -30, -1)]) == [0, 0]
    # Without the stray balance both are taken back.
    assert rest_left_to_clear([rest_row(200, 250, 0, 1), rest_row(-200, -250, 0, -1)]) == [-50, 50]
    # Öre left alone on one account does not hold back another.
    assert rest_left_to_clear([rest_row(500, "500.4", "0.4", 1), rest_row(0, 80, 0, 1)]) == [0, -80]

  def test_leaves_ore_cleared_past_zero_alone(self) -> None:
    """An earlier period's öre the momsredovisning swept."""
    assert (left(500, "500.4", "0.4"), left(500, "500.4", 0)) == (0, 0)
    # Also when a credit note turned the balance over: only the öre swept is past zero, and stays.
    assert left(-100, "0.4", 0, 1) == -100

  def test_leaves_the_period_balance_when_the_verifikat_moved_the_account_the_other_way(self) -> None:
    assert (left(300, -80, 0), left(-70, 25, 0)) == (300, -70)
    # Also when the side is known: a credit on output VAT, a debit on ruta 48.
    assert (left(300, -80, 0, 1), left(-70, 25, 0, -1)) == (300, -70)

  def test_on_an_account_the_period_has_no_balance_on_takes_back_what_was_cleared(self) -> None:
    """When nothing stands on that side."""
    assert (left(0, 0, 0), left(0, 80, 80), left(0, 80, 0), left(0, -80, 0)) == (0, 0, -80, 80)
