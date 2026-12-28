"""Port of src/lib/reports/__tests__/vat-settlement.test.ts: the momsredovisning proposal over stored verifikat, where Accounted's
test seeded the RPC's answer. Which period a settlement belongs to has its own tests (vat-settlement-match.test.ts)."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.reports.vat_declaration import calculate_vat_declaration
from api.reports.vat_manual_filing import build_filed_amounts
from api.reports.vat_settlement import (
  VatSettlementExistingEntry,
  VatSettlementProposal,
  build_vat_settlement_proposal,
  find_draft_vat_settlement,
  find_posted_vat_settlement,
  first_bookable_settlement_date,
  vat_settlement_booking_status,
)
from api.reports.vat_settlement_match import summarize_settlements
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

Q1 = ("quarterly", 2026, 1)
PAYABLE, REFUND, ROUNDING = "Moms att betala", "Moms att återfå", "Öres- och kronutjämning"

type Amounts = Sequence[tuple[str, float | str]]


@pytest_asyncio.fixture
async def empty(books: Books, accounted_sql: None) -> Books:
  """The company without the chart it is seeded with."""
  await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": books.company_id})
  return books


async def book(books: Books, day: str, *amounts: tuple[str, float | str], **columns: Any) -> str:
  """A posted verifikat of (account, amount), debit positive."""
  return await books.verifikat(day, *((account, max(Decimal(str(a)), 0), max(-Decimal(str(a)), 0)) for account, a in amounts), **columns)


async def fiscal_years(books: Books, *spans: tuple[str, str, str | None]) -> list[str]:
  """The company's räkenskapsår instead of 2026: (start, end, when it was closed)."""
  await books.session.execute(text("DELETE FROM fiscal_periods WHERE company_id = :c"), {"c": books.company_id})
  return [
    await books.insert("fiscal_periods", name=start, period_start=start, period_end=end, is_closed=closed is not None, locked_at=closed, closed_at=closed)
    for start, end, closed in spans
  ]


def lines(proposal: VatSettlementProposal) -> list[tuple[Any, ...]]:
  """(account, amount, text), debit positive; no line has both sides."""
  assert all(line["debit_amount"] == 0 or line["credit_amount"] == 0 for line in proposal["lines"])
  return [
    (line["account_number"], line["debit_amount"] - line["credit_amount"], *([line["line_description"]] if "line_description" in line else []))
    for line in proposal["lines"]
  ]


async def books_settlement(books: Books, description: str) -> str:
  columns = {"source_type": "vat_settlement", "voucher_number": 7, "description": description}
  return await book(books, "2026-03-31", ("2611", 100), ("2650", -100), **columns)


def d(amount: str) -> Decimal:
  return Decimal(amount)


@pytest.mark.asyncio
class TestBuildVatSettlementProposal:
  async def propose(self, books: Books, period: tuple[Any, int, int] = Q1, **options: Any) -> VatSettlementProposal:
    return await build_vat_settlement_proposal(books.session, books.company_id, *period, **options)

  async def test_clears_the_26xx_accounts_books_the_filed_net_on_2650_and_the_ore_gap_on_3740(self, empty: Books) -> None:
    # Revenue feeds ruta 05 but is never part of the settlement entry.
    await book(empty, "2026-02-10", ("2611", "-2500.75"), ("2641", "1000.5"), ("3001", -10003), ("1930", "11503.25"))
    proposal = await self.propose(empty)
    assert proposal["period"] == {"type": "quarterly", "year": 2026, "period": 1, "start": "2026-01-01", "end": "2026-03-31"}
    assert (proposal["period_label"], proposal["entry_date"], proposal["description"]) == ("Kvartal 1 2026", "2026-03-31", "Momsredovisning Kvartal 1 2026")
    assert (proposal["is_empty"], proposal["partly_settled"]) == (False, False)
    # 2 500 less 1 000: öretal faller bort.
    assert (proposal["filed_net"], proposal["rounding_amount"]) == (1500, d("0.25"))
    assert lines(proposal) == [("2611", d("2500.75")), ("2641", d("-1000.5")), ("2650", -1500, PAYABLE), ("3740", d("-0.25"), ROUNDING)]
    # The proposed entry always balances.
    assert sum(line["debit_amount"] - line["credit_amount"] for line in proposal["lines"]) == 0

  async def test_books_a_refund_period_as_a_1650_debit(self, empty: Books) -> None:
    await book(empty, "2026-06-10", ("2611", -100), ("2641", 400))
    proposal = await self.propose(empty, ("monthly", 2026, 6))
    assert (proposal["filed_net"], proposal["rounding_amount"]) == (-300, 0)
    assert lines(proposal) == [("2611", 100), ("2641", -400), ("1650", 300, REFUND)]

  async def test_clears_an_account_sitting_on_the_wrong_side(self, empty: Books) -> None:
    """Credit notes exceeded sales."""
    await book(empty, "2026-02-10", ("2611", 50))
    proposal = await self.propose(empty, ("monthly", 2026, 2))
    assert proposal["filed_net"] == -50
    assert lines(proposal) == [("2611", -50), ("1650", 50, REFUND)]

  async def test_is_empty_without_vat_account_activity(self, empty: Books) -> None:
    await book(empty, "2026-05-10", ("3001", -1000))
    proposal = await self.propose(empty, ("quarterly", 2026, 2))
    assert (proposal["is_empty"], proposal["lines"], proposal["filed_net"]) == (True, [], 0)

  async def test_uses_the_rakenskapsar_bounds_for_yearly_vat(self, empty: Books) -> None:
    [year] = await fiscal_years(empty, ("2025-07-01", "2026-06-30", None))
    await book(empty, "2025-08-10", ("2611", -100), ("2641", 25), fiscal_period_id=year)
    proposal = await self.propose(empty, ("yearly", 2026, 1), fiscal_period_id=year)
    assert (proposal["period"]["start"], proposal["period"]["end"]) == ("2025-07-01", "2026-06-30")
    assert (proposal["entry_date"], proposal["description"]) == ("2026-06-30", "Momsredovisning Helår 2026")
    assert proposal["filed_net"] == 75

  async def test_surfaces_existing_vat_settlement_entries_in_the_period(self, empty: Books) -> None:
    await book(empty, "2026-02-10", ("2611", -100))
    tagged = await book(empty, "2026-03-31", source_type="vat_settlement", voucher_series="M", voucher_number=3)
    assert (await self.propose(empty))["existing_entries"] == [
      {"id": tagged, "status": "posted", "entry_date": "2026-03-31", "source_type": "vat_settlement", "voucher_series": "M", "voucher_number": 3}
    ]

  async def test_labels_a_settlement_without_the_byte_order_mark_js_trims(self, empty: Books) -> None:
    entry = await books_settlement(empty, "\ufeffMoms Q1\ufeff")
    [settlement] = await summarize_settlements(empty.session, empty.company_id, [entry])
    assert settlement["label"] == "A7 \ufeffMoms Q1"

  async def test_lists_every_posted_settlement_and_caps_only_the_drafts(self, empty: Books) -> None:
    """#3646."""
    await book(empty, "2026-02-10", ("2611", -100))
    settlement = {"source_type": "vat_settlement", "voucher_series": "M"}
    posted = [await book(empty, f"2026-03-{day:02d}", voucher_number=day, **settlement) for day in range(1, 7)]
    drafts = [await book(empty, f"2026-03-{day}", voucher_number=day, status="draft", **settlement) for day in range(11, 17)]
    listed = (await self.propose(empty))["existing_entries"]
    assert [e["id"] for e in listed] == [*reversed(drafts[1:]), *reversed(posted)]

  async def test_gates_on_a_manual_settlement_shaped_entry_and_still_proposes_the_full_clear(self, empty: Books) -> None:
    """#984."""
    await book(empty, "2026-02-10", ("2611", -100), ("2641", 25))
    manual = await book(empty, "2026-03-31", ("2611", 100), ("2641", -25), ("2650", -75), voucher_number=9)
    proposal = await self.propose(empty)
    assert (proposal["is_empty"], proposal["partly_settled"], proposal["filed_net"]) == (False, False, 75)
    assert lines(proposal) == [("2611", 100), ("2641", -25), ("2650", -75, PAYABLE)]
    assert proposal["existing_entries"] == [
      {"id": manual, "status": "posted", "entry_date": "2026-03-31", "source_type": "manual", "voucher_series": "A", "voucher_number": 9}
    ]

  async def test_does_not_gate_on_a_storno_of_a_settlement(self, empty: Books) -> None:
    """Annullera must re-enable booking."""
    await book(empty, "2026-02-10", ("2611", -100))
    reversed_ = await book(empty, "2026-03-31", ("2611", 100), ("2650", -100), status="reversed")
    await book(empty, "2026-03-31", ("2611", -100), ("2650", 100), source_type="storno", reverses_id=reversed_)
    proposal = await self.propose(empty)
    assert proposal["existing_entries"] == []
    assert proposal["filed_net"] == 100
    assert lines(proposal) == [("2611", 100), ("2650", -100, PAYABLE)]

  async def test_ignores_a_plain_vat_payment_on_2650(self, empty: Books) -> None:
    """Paying last period's VAT debt touches no declaration account."""
    await book(empty, "2026-02-10", ("2611", -100))
    await book(empty, "2026-02-12", ("2650", 75), ("1930", -75))
    proposal = await self.propose(empty)
    assert proposal["existing_entries"] == []
    assert proposal["filed_net"] == 100
    assert lines(proposal) == [("2611", 100), ("2650", -100, PAYABLE)]

  async def test_throws_when_the_existing_settlement_lookup_fails(self, empty: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    """The UI gate depends on it."""
    await book(empty, "2026-02-10", ("2611", -100))
    fail_reading(monkeypatch, empty, "source_type = 'vat_settlement' AND status IN ('draft', 'posted')\n")
    with pytest.raises(RuntimeError, match="^existing vat_settlement lookup failed: boom$"):
      await self.propose(empty)


def fail_reading(monkeypatch: pytest.MonkeyPatch, books: Books, sql: str) -> None:
  """Every statement with `sql` in it is refused by the database."""
  execute = books.session.execute

  async def guarded(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if sql in str(statement):
      raise DBAPIError(str(statement), None, Exception("boom"))
    return await execute(statement, *args, **kwargs)

  monkeypatch.setattr(books.session, "execute", guarded)


@pytest_asyncio.fixture
async def own_rutor(empty: Books) -> Books:
  """2616 is VMB in BAS (ruta 10); this chart routes it to ruta 30, and 2617, which BAS does not know, to ruta 30 as well."""
  for account in ("2616", "2617"):
    await empty.insert(
      "chart_of_accounts",
      account_number=account,
      account_name="Utgående moms",
      account_class=2,
      account_group="26",
      account_type="liability",
      normal_balance="credit",
      vat_box="30",
    )
  await book(empty, "2026-02-10", ("2611", "-100.6"), ("2616", "-100.6"), ("2617", "-50.3"), ("2641", "30.9"))
  return empty


@pytest.mark.asyncio
class TestTheDeclarationsOwnRutor:
  """crm#1171."""

  async def test_nets_the_ruta_49_the_declaration_files_the_companys_momsrutor_included(self, own_rutor: Books) -> None:
    proposal = await build_vat_settlement_proposal(own_rutor.session, own_rutor.company_id, *Q1)
    declaration = await calculate_vat_declaration(own_rutor.session, own_rutor.company_id, *Q1)
    # Ruta 10 is 100, ruta 30 is 150 (150.90) and ruta 48 is 30. Read by BAS number alone it was 171.
    assert proposal["filed_net"] == build_filed_amounts(declaration["rutor"])["net"] == 220

  async def test_clears_a_26xx_account_bas_does_not_know(self, own_rutor: Books) -> None:
    assert lines(await build_vat_settlement_proposal(own_rutor.session, own_rutor.company_id, *Q1)) == [
      ("2611", d("100.6")),
      ("2616", d("100.6")),
      ("2617", d("50.3")),
      ("2641", d("-30.9")),
      ("2650", -220, PAYABLE),
      ("3740", d("-0.6"), ROUNDING),
    ]


CLOSED_YEAR = ("2025-10-01", "2026-09-30", "2026-10-10T18:58:16+00:00")
OPEN_YEAR = ("2026-10-01", "2027-09-30", None)


@pytest.mark.asyncio
class TestEntryDate:
  """crm#1171."""

  async def test_keeps_the_periods_last_day_when_the_books_accept_it(self, empty: Books) -> None:
    [year] = await fiscal_years(empty, OPEN_YEAR)
    await book(empty, "2026-11-10", ("2611", -100), fiscal_period_id=year)
    proposal = await build_vat_settlement_proposal(empty.session, empty.company_id, "quarterly", 2026, 4)
    assert (proposal["entry_date"], proposal["entry_date_reason"]) == ("2026-12-31", None)

  async def test_moves_to_the_first_open_day_after_a_closed_year_and_says_why(self, empty: Books) -> None:
    closed, following = await fiscal_years(empty, CLOSED_YEAR, OPEN_YEAR)
    await book(empty, "2026-02-10", ("2611", -100), fiscal_period_id=closed)
    # The existing-settlement lookup reaches the moved date.
    text_ = "Momsredovisning Helår 2026"
    draft = await book(empty, "2026-10-01", source_type="vat_settlement", status="draft", description=text_, fiscal_period_id=following)
    proposal = await build_vat_settlement_proposal(empty.session, empty.company_id, "yearly", 2026, 1, fiscal_period_id=closed)
    assert (proposal["entry_date"], proposal["entry_date_reason"]) == ("2026-10-01", "period_closed")
    assert [e["id"] for e in proposal["existing_entries"]] == [draft]

  async def test_gates_on_a_settlement_after_the_period_with_its_own_text_only(self, empty: Books) -> None:
    closed, following = await fiscal_years(empty, CLOSED_YEAR, OPEN_YEAR)
    await book(empty, "2026-08-10", ("2611", -100), fiscal_period_id=closed)
    settlement = {"source_type": "vat_settlement", "fiscal_period_id": following}
    ours = await book(empty, "2026-10-01", description="Momsredovisning Kvartal 3 2026", voucher_number=1, **settlement)
    await book(empty, "2026-10-01", description="Momsredovisning Kvartal 2 2026", voucher_number=2, **settlement)
    proposal = await build_vat_settlement_proposal(empty.session, empty.company_id, "quarterly", 2026, 3)
    assert proposal["entry_date"] == "2026-10-01"
    assert proposal["existing_entries"] == [
      {"id": ours, "status": "posted", "entry_date": "2026-10-01", "source_type": "vat_settlement", "voucher_series": "A", "voucher_number": 1}
    ]

  async def test_throws_when_the_lock_state_cannot_be_read(self, empty: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await book(empty, "2026-02-10", ("2611", -100))
    fail_reading(monkeypatch, empty, "is_closed, locked_at FROM fiscal_periods")
    with pytest.raises(RuntimeError, match="^settlement fiscal period lookup failed: boom$"):
      await build_vat_settlement_proposal(empty.session, empty.company_id, *Q1)


def fy(start: str, end: str, state: str) -> Any:
  return {"period_start": start, "period_end": end, "is_closed": state == "closed", "locked_at": "2026-01-10T00:00:00Z" if state == "locked" else None}


@pytest.mark.parametrize(
  ("period_end", "locked_through", "years", "found"),
  [
    pytest.param("2026-03-31", None, [], ("2026-03-31", None), id="nothing covers it"),
    pytest.param("2026-03-31", "2026-06-30", [fy("2026-01-01", "2026-12-31", "open")], ("2026-07-01", "company_lock_date"), id="past the lock date"),
    pytest.param(
      "2025-12-31",
      "2025-12-31",
      [fy("2026-01-01", "2026-12-31", "locked"), fy("2027-01-01", "2027-12-31", "open")],
      ("2027-01-01", "company_lock_date"),
      id="past a locked year after the lock date, the first reason kept",
    ),
    pytest.param(
      "2025-12-31",
      None,
      [fy("2025-01-01", "2025-12-31", "locked"), fy("2026-01-01", "2026-12-31", "open")],
      ("2026-01-01", "period_locked"),
      id="a locked, not closed, year",
    ),
    pytest.param("2025-12-31", None, [fy("2025-01-01", "2025-12-31", "closed")], ("2026-01-01", "period_closed"), id="no next year yet"),
  ],
)
def test_the_first_bookable_settlement_date(period_end: str, locked_through: str | None, years: list[Any], found: tuple[str, str | None]) -> None:
  assert first_bookable_settlement_date(period_end, locked_through, years) == found


class TestUiGateHelpers:
  POSTED: VatSettlementExistingEntry = {
    "id": "je-posted",
    "status": "posted",
    "entry_date": "2026-06-30",
    "source_type": "vat_settlement",
    "voucher_series": "A",
    "voucher_number": 83,
  }
  DRAFT: VatSettlementExistingEntry = {**POSTED, "id": "je-draft", "status": "draft", "voucher_number": 84}

  def test_picks_the_posted_settlement_over_a_draft(self) -> None:
    entries = [self.DRAFT, self.POSTED]
    assert find_posted_vat_settlement(entries) == self.POSTED
    assert find_draft_vat_settlement(entries) is None
    assert vat_settlement_booking_status(entries) == "booked"

  def test_surfaces_a_draft_only_when_nothing_is_posted(self) -> None:
    assert find_posted_vat_settlement([self.DRAFT]) is None
    assert find_draft_vat_settlement([self.DRAFT]) == self.DRAFT
    assert vat_settlement_booking_status([self.DRAFT]) == "draft"

  def test_is_none_when_the_period_has_no_settlement(self) -> None:
    assert find_posted_vat_settlement([]) is None
    assert vat_settlement_booking_status([]) == vat_settlement_booking_status(None) == "none"
