"""Port of src/lib/invoices/__tests__/rot-rut-payout-recognition.test.ts (16): kontantmetodens second step at the payout (ML
2023:200 7 kap. 16 §; Skatteverket, "Så fungerar rotavdraget"), over real invoices, payments and verifikat."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, build_invoice_registration_lines
from api.bookkeeping.rot_rut_entries import build_rot_rut_payout_lines
from api.invoices import rot_rut_payout_recognition
from api.invoices.rot_rut_payout_recognition import DeductionShareBooked, PayoutRecognition, get_deduction_share_booked_by_payout, get_payout_recognition
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TWO_STEP_PAYMENT = [("1930", 8750, 0), ("3001", 0, 7000), ("2611", 0, 1750)]
PAYMENT_WITH_1513 = [("1930", 8750, 0), ("1513", 3750, 0), ("3001", 0, 10000), ("2611", 0, 2500)]


class Books:
  """One kontantmetod company with a begäran; `invoice` adds a paid ROT invoice of 12 500 kr (3 750 kr avdrag) to it."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.period: UUID | None = None

  async def open(self, *, method: str = "cash", requested: int = 3750) -> None:
    await upsert_settings(self.session, self.company, self.user.id, accounting_method=method, entity_type="aktiebolag")
    self.period = await insert_period(self.session, self.company, self.user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))
    await insert_request(self.session, self.company, self.user, requested_total=requested)

  async def entry(self, lines: Any, *, entry_date: date = date(2026, 9, 20), period: UUID | None = None, **columns: Any) -> UUID:
    period = period or self.period
    assert period is not None
    entry, _ = await insert_entry(self.session, self.company, self.user.id, period, lines, entry_date=entry_date, **columns)
    return entry

  async def invoice(self, number: str = "1042", *, payment: Any = TWO_STEP_PAYMENT, decided: int | None = None, **columns: Any) -> tuple[UUID, UUID]:
    values: dict[str, Any] = {"status": "paid", "deduction_total": 3750, **columns}
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, invoice_number=number, **values)
    await self.session.execute(
      text("""
        INSERT INTO invoice_items (id, invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount,
                                   deduction_type, deduction_amount)
        VALUES (:id, :i, 0, 'Arbete', 1, 'st', 10000, 10000, 25, 2500, 'rot', 3750)
      """),
      {"id": uuid4(), "i": invoice_id},
    )
    await self.session.execute(
      text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount, decided_amount) VALUES (:r, :i, 3750, :d)"),
      {"r": REQUEST_ID, "i": invoice_id, "d": decided},
    )
    entry = await self.entry(payment, source_type="invoice_cash_payment")
    await self.session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :i, '2026-09-20', 8750, 'SEK', :je)
      """),
      {"u": self.user.id, "c": self.company, "i": invoice_id, "je": entry},
    )
    return invoice_id, entry

  async def recognise(self, paid: int = 3750, payment_date: str = "2026-10-10", requested: int = 3750) -> Any:
    return await get_payout_recognition(self.session, self.company, {"id": REQUEST_ID, "requested_total": requested}, paid, payment_date)

  async def next_year(self) -> UUID:
    return await insert_period(self.session, self.company, self.user.id, start=date(2027, 1, 1), end=date(2027, 12, 31))

  async def withdraw(self) -> None:
    """The invoice is in no begäran."""
    await self.session.execute(text("DELETE FROM rot_rut_payout_request_items WHERE request_id = :r"), {"r": REQUEST_ID})

  async def pay_out(self, status: str, paid: int, *, entry_date: date = date(2026, 10, 10), period: UUID | None = None) -> None:
    """Skatteverket's payout of `paid` booked, and the begäran settled with it."""
    entry = await self.entry([("1930", paid, 0), ("3001", 0, paid)], entry_date=entry_date, period=period, source_type="rot_rut_payout", voucher_number=90)
    await self.session.execute(
      text("UPDATE rot_rut_payout_requests SET status = :s, decided_total = :d, settlement_journal_entry_id = :je WHERE id = :r"),
      {"s": status, "d": paid, "je": entry, "r": REQUEST_ID},
    )

  async def booked_share(self, invoice_id: UUID, journal_entry_id: UUID | None = None, credit_date: str = "2026-10-20") -> Any:
    invoice = {"id": str(invoice_id), "journal_entry_id": journal_entry_id and str(journal_entry_id)}
    return await get_deduction_share_booked_by_payout(self.session, self.company, invoice, credit_date)


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User) -> Books:
  return Books(session, company, user)


def net(lines: Any) -> dict[str, Decimal]:
  out: dict[str, Decimal] = defaultdict(Decimal)
  for line in lines:
    out[line["account_number"]] += Decimal(str(line["credit_amount"])) - Decimal(str(line["debit_amount"]))
  return {account: amount for account, amount in out.items() if amount}


def recognised(result: Any) -> PayoutRecognition:
  assert result.code is None
  assert result.recognition is not None
  return result.recognition


class TestGetPayoutRecognition:
  async def test_faktureringsmetoden_nothing_to_recognise_nothing_else_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.open(method="accrual")
    await books.invoice()

    async def unread(*_: Any) -> None:
      raise AssertionError("read past the accounting method")

    monkeypatch.setattr(rot_rut_payout_recognition, "resolve_company_entity_type", unread)
    result = await books.recognise()
    assert (result.recognition, result.code) == (None, None)

  async def test_a_kontantmetod_invoice_paid_without_1513_books_3000_revenue_and_750_moms(self, books: Books) -> None:
    await books.open()
    await books.invoice()
    recognition = recognised(await books.recognise())
    assert recognition.amount == 3750
    assert net(recognition.lines) == {"3001": 3000, "2611": 750}

  async def test_a_payment_voucher_that_already_debited_1513_keeps_the_1513_path(self, books: Books) -> None:
    await books.open()
    await books.invoice(payment=PAYMENT_WITH_1513)
    assert (await books.recognise()).recognition is None

  async def test_an_invoice_linked_to_its_own_verifikat_keeps_the_1513_path(self, books: Books) -> None:
    await books.open()
    carry = await books.entry([("1510", 8750, 0), ("1513", 3750, 0), ("3001", 0, 10000), ("2611", 0, 2500)])
    await books.invoice(journal_entry_id=carry)
    assert (await books.recognise()).recognition is None

  async def test_a_customer_payment_in_an_earlier_rakenskapsar_keeps_the_1513_path(self, books: Books) -> None:
    await books.open()
    await insert_period(books.session, books.company, books.user.id, start=date(2027, 1, 1), end=date(2027, 12, 31))
    await books.invoice()
    assert (await books.recognise(payment_date="2027-01-12")).recognition is None

  async def test_no_live_kontantmetod_payment_voucher_keeps_the_1513_path(self, books: Books) -> None:
    await books.open()
    _, payment = await books.invoice()
    storno = await books.entry([(account, credit, debit) for account, debit, credit in TWO_STEP_PAYMENT], source_type="storno")
    await books.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno, "id": payment})
    assert (await books.recognise()).recognition is None

  async def test_a_partly_approved_claim_books_revenue_and_moms_on_what_skatteverket_paid_only(self, books: Books) -> None:
    await books.open()
    await books.invoice(decided=3000)
    recognition = recognised(await books.recognise(3000))
    assert recognition.amount == 3000
    assert net(recognition.lines) == {"3001": 2400, "2611": 600}

  async def test_several_invoices_take_the_besluts_per_invoice_amounts(self, books: Books) -> None:
    await books.open(requested=7500)
    first, _ = await books.invoice("1042", decided=3750)
    second, _ = await books.invoice("1043", decided=1250)
    recognition = recognised(await books.recognise(5000, requested=7500))
    assert {i["invoiceId"]: i["paid"] for i in recognition.invoices} == {str(first): 3750, str(second): 1250}
    assert net(recognition.lines) == {"3001": 4000, "2611": 1000}

  async def test_several_invoices_with_only_a_total_known_are_refused(self, books: Books) -> None:
    await books.open(requested=7500)
    await books.invoice("1042")
    await books.invoice("1043")
    assert (await books.recognise(5000, requested=7500)).code == "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN"

  async def test_a_credited_invoice_keeps_the_1513_path_what_is_paid_on_it_is_owed_back(self, books: Books) -> None:
    await books.open()
    await books.invoice(status="credited")
    assert (await books.recognise()).recognition is None

  async def test_customer_payment_and_payout_together_book_exactly_what_faktureringsmetoden_books_per_account(self, books: Books) -> None:
    await books.open()
    invoice_id, _ = await books.invoice()
    row = await books.session.execute(
      text("SELECT i.*, (SELECT json_agg(it) FROM invoice_items it WHERE it.invoice_id = i.id) AS items FROM invoices i WHERE i.id = :id"), {"id": invoice_id}
    )
    invoice = dict(row.mappings().one())

    def lines(*rows: tuple[str, int, int]) -> list[dict[str, Any]]:
      return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in rows]

    accrual = net(
      [
        *build_invoice_registration_lines(invoice, "aktiebolag"),
        *lines(("1930", 8750, 0), ("1510", 0, 8750), ("1930", 3750, 0), ("1513", 0, 3750)),
      ]
    )
    payment = build_invoice_cash_lines(invoice, "aktiebolag", None, "1930", options={"deferDeductionShare": True})["lines"]
    recognition = recognised(await books.recognise())
    payout = build_rot_rut_payout_lines(
      {
        "bankAccount": "1930",
        "legs": [
          {
            "requestId": str(REQUEST_ID),
            "requestName": "ROT 2026-10",
            "deductionType": "rot",
            "amount": 3750,
            "recognition": {"amount": recognition.amount, "lines": recognition.lines},
          }
        ],
      }
    )["lines"]
    assert "1513" not in {line["account_number"] for line in payout}
    assert net([*payment, *payout]) == accrual == {"1930": -12500, "3001": 10000, "2611": 2500}


class TestGetDeductionShareBookedByPayout:
  """The kreditfaktura question."""

  async def test_0_paid_under_the_two_steps_and_no_payout_booked_the_begaran_pending_or_none(self, books: Books) -> None:
    await books.open()
    invoice_id, _ = await books.invoice()
    await books.session.execute(text("UPDATE rot_rut_payout_requests SET status = 'submitted' WHERE id = :r"), {"r": REQUEST_ID})
    assert await books.booked_share(invoice_id) == DeductionShareBooked(booked_sek=Decimal(0))
    await books.withdraw()
    assert await books.booked_share(invoice_id) == DeductionShareBooked(booked_sek=Decimal(0))

  async def test_the_whole_share_once_a_payout_paid_the_begaran_in_full(self, books: Books) -> None:
    await books.open()
    invoice_id, _ = await books.invoice(decided=3750)
    await books.pay_out("paid", 3750)
    assert await books.booked_share(invoice_id) == DeductionShareBooked(booked_sek=Decimal(3750))

  async def test_a_partial_payout_is_what_skatteverket_paid_on_the_invoice_never_the_whole_share(self, books: Books) -> None:
    await books.open()
    invoice_id, _ = await books.invoice()
    await books.pay_out("partially_paid", 3000)
    assert await books.booked_share(invoice_id) == DeductionShareBooked(booked_sek=Decimal(3000))

  async def test_a_partial_payout_over_two_invoices_is_the_besluts_amount_on_this_one(self, books: Books) -> None:
    await books.open(requested=7500)
    invoice_id, _ = await books.invoice(decided=1250)
    await books.invoice("1043", decided=3750)
    await books.pay_out("partially_paid", 5000)
    assert await books.booked_share(invoice_id) == DeductionShareBooked(booked_sek=Decimal(1250))

  async def test_refuses_a_partial_beslut_over_several_invoices_that_names_no_per_invoice_amounts(self, books: Books) -> None:
    await books.open(requested=7500)
    invoice_id, _ = await books.invoice()
    await books.invoice("1043")
    await books.pay_out("partially_paid", 5000)
    assert (await books.booked_share(invoice_id)).code == "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN"

  async def test_none_when_the_payment_carried_1513_or_the_invoice_has_its_own_verifikat(self, books: Books) -> None:
    await books.open()
    on_receivable, _ = await books.invoice(payment=PAYMENT_WITH_1513)
    assert await books.booked_share(on_receivable) == DeductionShareBooked()
    two_step, entry = await books.invoice("1043")
    assert (await books.booked_share(two_step)).booked_sek == 0
    assert await books.booked_share(two_step, entry) == DeductionShareBooked()

  async def test_none_when_the_payment_is_in_an_earlier_rakenskapsar_than_its_payout(self, books: Books) -> None:
    await books.open()
    invoice_id, _ = await books.invoice()
    await books.pay_out("paid", 3750, entry_date=date(2027, 1, 12), period=await books.next_year())
    assert await books.booked_share(invoice_id, credit_date="2027-02-01") == DeductionShareBooked()

  async def test_none_when_the_payment_is_in_an_earlier_rakenskapsar_than_the_credit_and_no_payout(self, books: Books) -> None:
    await books.open()
    invoice_id, _ = await books.invoice()
    await books.withdraw()
    await books.next_year()
    assert await books.booked_share(invoice_id, credit_date="2027-02-01") == DeductionShareBooked()
