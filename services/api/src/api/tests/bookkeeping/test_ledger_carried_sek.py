"""Port of src/lib/bookkeeping/__tests__/ledger-carried-sek.test.ts.

What the ledger carries is document_carried_sek (api.documents.carried_sek), every voucher shape of it in
tests/documents/test_pg_document_carried_sek.py. Here the seam: the question asked, the answers passed on, and what a
payment clears. The grids against Node are tests/parity/bookkeeping/test_parity_bookkeeping_api15.py's."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.ledger_carried_sek import carried_sek, carried_sek_of, cleared_sek, paid_of_cleared_sek, stated_settlement
from api.documents import carried_sek as document_ledger
from api.tests.bookkeeping.proposal_preview_fakes import fake_has_ore_to_round
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SESSION: Any = object()
COMPANY = UUID(int=1)
DOCUMENT = UUID(int=2)


def d(value: str) -> Decimal:
  return Decimal(value)


class Ledger:
  """document_carried_sek with a fixed answer, and what it was asked."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.answer: Any = None
    self.asked: list[tuple[Any, ...]] = []

    async def document_carried_sek(*args: Any) -> Any:
      self.asked.append(args)
      if isinstance(self.answer, Exception):
        raise self.answer
      return self.answer

    monkeypatch.setattr(document_ledger, "document_carried_sek", document_carried_sek)

  def carries(self, sek: str) -> None:
    self.answer = {"ok": True, "sek": d(sek)}

  def refuses(self, reason: str) -> None:
    self.answer = {"ok": False, "reason": reason}


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> Ledger:
  fake_has_ore_to_round(monkeypatch)
  return Ledger(monkeypatch)


class TestClearedSek:
  def test_a_full_settlement_clears_exactly_what_the_ledger_carries_not_the_rate(self) -> None:
    assert cleared_sek(amount=d("176.7"), remaining=d("176.7"), carried=d("1965.44"), rate=d("11.123")) == d("1965.44")

  def test_a_part_payment_clears_its_share_and_the_rest_what_is_left(self) -> None:
    first = cleared_sek(amount=d("12.5"), remaining=d("37.5"), carried=d("361.55"), rate=d("9.6414"))
    assert first == d("120.52")
    assert cleared_sek(amount=25, remaining=25, carried=d("361.55") - first, rate=d("9.6414")) == d("241.03")

  def test_with_no_ledger_figure_the_amount_at_the_booking_rate(self) -> None:
    assert cleared_sek(amount=30, remaining=30, carried=None, rate=d("10.9455")) == d("328.37")
    assert cleared_sek(amount=15, remaining=30, carried=None, rate=d("10.9455")) == d("164.18")


class TestPaidOfClearedSek:
  def test_the_ledger_figure_pays_the_whole_remainder_whatever_the_rate_reads(self) -> None:
    assert paid_of_cleared_sek(sek=d("120.23"), remaining=d("126.39"), carried=d("120.23"), rate=d("0.9512")) == d("126.39")
    assert paid_of_cleared_sek(sek=d("126.37"), remaining=d("132.86"), carried=d("126.37"), rate=d("0.9512")) == d("132.86")
    assert paid_of_cleared_sek(sek=11500, remaining=1000, carried=11500, rate=11) == 1000

  def test_less_than_that_pays_its_share_of_the_ledger_not_the_rate(self) -> None:
    assert paid_of_cleared_sek(sek=5750, remaining=1000, carried=11500, rate=11) == 500

  def test_more_than_that_stays_more_for_the_overshoot_guard(self) -> None:
    assert paid_of_cleared_sek(sek=12650, remaining=1000, carried=11500, rate=11) == 1100

  def test_with_no_ledger_figure_at_the_rate(self) -> None:
    assert paid_of_cleared_sek(sek=d("5748.35"), remaining=1000, carried=None, rate=d("11.4967")) == 500

  def test_reads_cleared_sek_back_a_part_and_the_rest_pay_the_whole_remainder(self) -> None:
    figures: dict[str, Any] = {"remaining": d("37.5"), "carried": d("361.55"), "rate": d("9.6414")}
    assert paid_of_cleared_sek(sek=cleared_sek(amount=d("12.5"), **figures), **figures) == d("12.5")


class TestStatedSettlement:
  def test_the_bank_takes_the_rate_figure_plus_the_difference_the_ore_the_ledger_adds_is_the_kursdifferens(self) -> None:
    assert stated_settlement(cleared=d("1965.44"), sek_at_rate=d("1965.43"), difference=d("13.61")) == (d("1979.04"), d("13.6"))

  def test_a_rattelse_inside_the_limit_moves_the_gain_never_the_bank(self) -> None:
    assert stated_settlement(cleared=10500, sek_at_rate=11000, difference=200) == (11200, 700)
    assert stated_settlement(cleared=11500, sek_at_rate=11000, difference=-100) == (10900, -600)

  def test_a_stated_zero_is_a_statement_exactly_the_rate_figure_arrived(self) -> None:
    assert stated_settlement(cleared=d("1965.44"), sek_at_rate=d("1965.43"), difference=0) == (d("1965.43"), d("-0.01"))

  def test_nothing_stated_the_debt_was_paid_as_it_stands_nothing_gained(self) -> None:
    assert stated_settlement(cleared=d("1965.44"), sek_at_rate=d("1965.43")) == (d("1965.44"), 0)

  def test_a_difference_that_closes_the_gap_leaves_none(self) -> None:
    assert stated_settlement(cleared=d("1965.44"), sek_at_rate=d("1965.43"), difference=d("0.01")) == (d("1965.44"), 0)


@pytest.mark.asyncio
class TestCarriedSek:
  async def test_asks_the_one_definition_for_this_company_side_and_document(self, ledger: Ledger) -> None:
    ledger.carries("1965.44")
    assert await carried_sek(SESSION, COMPANY, "customer", str(DOCUMENT)) == {"ok": True, "sek": d("1965.44")}
    assert ledger.asked == [(SESSION, COMPANY, "customer", DOCUMENT)]

  async def test_passes_on_the_reason_the_ledger_cannot_say(self, ledger: Ledger) -> None:
    ledger.refuses("payment_voucher_shared")
    assert await carried_sek(SESSION, COMPANY, "supplier", DOCUMENT) == {"ok": False, "reason": "payment_voucher_shared"}

  async def test_raises_on_a_read_error(self, ledger: Ledger) -> None:
    ledger.answer = RuntimeError("statement timeout")
    with pytest.raises(RuntimeError, match="statement timeout"):
      await carried_sek(SESSION, COMPANY, "supplier", DOCUMENT)


INVOICE: dict[str, Any] = {
  "id": DOCUMENT,
  "currency": "SEK",
  "total": d("17176.25"),
  "remaining_amount": d("17176.25"),
  "paid_amount": 0,
  "journal_entry_id": UUID(int=3),
}


@pytest.mark.asyncio
class TestCarriedSekOf:
  async def test_a_kronor_document_without_the_ore_to_round_costs_no_read(self, ledger: Ledger) -> None:
    for currency in ("SEK", None):
      assert await carried_sek_of(SESSION, COMPANY, "customer", {"id": DOCUMENT, "currency": currency}) is None
    assert ledger.asked == []

  async def test_answers_the_figure_or_none_for_a_door_that_falls_back_to_the_rate(self, ledger: Ledger) -> None:
    ledger.carries("10")
    assert await carried_sek_of(SESSION, COMPANY, "supplier", {"id": DOCUMENT, "currency": "EUR"}) == 10
    ledger.refuses("no_registration_voucher")
    assert await carried_sek_of(SESSION, COMPANY, "supplier", {"id": DOCUMENT, "currency": "EUR"}) is None

  # A SEK customer invoice whose issue verifikat booked the öresavrundning (crm#1553).
  async def test_answers_what_1510_carries_when_it_is_the_remainder_rounded(self, ledger: Ledger) -> None:
    ledger.carries("17176")
    assert await carried_sek_of(SESSION, COMPANY, "customer", INVOICE) == 17176
    assert ledger.asked == [(SESSION, COMPANY, "customer", DOCUMENT)]

  async def test_none_when_1510_carries_the_remainder_a_krona_or_more_off_it_or_the_ledger_cannot_say(self, ledger: Ledger) -> None:
    for sek in ("17176.25", "17000"):
      ledger.carries(sek)
      assert await carried_sek_of(SESSION, COMPANY, "customer", INVOICE) is None
    ledger.refuses("registration_voucher_shared")
    assert await carried_sek_of(SESSION, COMPANY, "customer", INVOICE) is None

  async def test_reads_nothing_for_a_whole_krona_remainder_no_issue_verifikat_or_a_supplier_invoice(self, ledger: Ledger) -> None:
    ledger.carries("1")
    assert await carried_sek_of(SESSION, COMPANY, "customer", {**INVOICE, "total": d("17176.00"), "remaining_amount": d("17176.00")}) is None
    assert await carried_sek_of(SESSION, COMPANY, "customer", {**INVOICE, "journal_entry_id": None}) is None
    assert await carried_sek_of(SESSION, COMPANY, "supplier", INVOICE) is None
    assert ledger.asked == []

  async def test_reads_the_remainder_after_a_part_payment_and_a_numeric_string(self, ledger: Ledger) -> None:
    ledger.carries("12176")
    assert await carried_sek_of(SESSION, COMPANY, "customer", {**INVOICE, "remaining_amount": "12176.25", "paid_amount": 5000}) == 12176

  async def test_reads_a_whole_krona_remainder_left_by_a_part_payment_the_total_has_the_ore_and_1510_still_carries_them(self, ledger: Ledger) -> None:
    # 17 176,25 issued at 17 176, a part payment of 5 000,25: 12 176 open while 1510 carries 12 175,75.
    ledger.carries("12175.75")
    assert await carried_sek_of(SESSION, COMPANY, "customer", {**INVOICE, "remaining_amount": 12176, "paid_amount": d("5000.25")}) == d("12175.75")
    assert len(ledger.asked) == 1

  async def test_still_reads_a_remainder_with_ore_when_the_total_is_whole_kronor(self, ledger: Ledger) -> None:
    # 1 000 with a payment typed as Cr 1510 333 / Cr 3740 0,33 of 333,33: 666,67 open, 1510 carries 667.
    ledger.carries("667")
    row = {**INVOICE, "total": 1000, "remaining_amount": d("666.67"), "paid_amount": d("333.33")}
    assert await carried_sek_of(SESSION, COMPANY, "customer", row) == 667

  async def test_without_the_total_on_the_row_gates_on_the_remainder_as_before(self, ledger: Ledger) -> None:
    ledger.carries("1")
    row = {"id": DOCUMENT, "currency": "SEK", "remaining_amount": 12176, "journal_entry_id": UUID(int=3)}
    assert await carried_sek_of(SESSION, COMPANY, "customer", row) is None
    assert ledger.asked == []


@pytest.mark.asyncio
async def test_over_a_real_issue_verifikat_that_booked_its_ore_on_3740(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_has_ore_to_round(monkeypatch)
  s = await seed_company(session)
  lines = [Line("1510", debit_amount=1250), Line("3740", debit_amount="0.40"), Line("3001", credit_amount="1250.40")]
  entry = await insert_posted_journal_entry(session, s, voucher_number=1, source_type="invoice_created", lines=lines)
  customer = await session.scalar(
    text("INSERT INTO customers (user_id, company_id, name, customer_type) VALUES (:u, :c, 'Kund AB', 'swedish_business') RETURNING id"),
    {"u": s.user_id, "c": s.company_id},
  )
  invoice = (
    (
      await session.execute(
        text("""
          INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, total,
            remaining_amount, journal_entry_id)
          VALUES (:u, :c, :customer, '1001', '2026-03-10', '2026-04-09', 'sent', 'SEK', 1000.40, 1250.40, 1250.40, :je)
          RETURNING id, currency, total, remaining_amount, paid_amount, journal_entry_id
        """),
        {"u": s.user_id, "c": s.company_id, "customer": customer, "je": entry},
      )
    )
    .mappings()
    .one()
  )
  assert await carried_sek_of(session, s.company_id, "customer", invoice) == 1250
