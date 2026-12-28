"""Port of src/lib/invoices/__tests__/rot-rut-payout-recognition.test.ts (16): kontantmetodens second step at the payout (ML
2023:200 7 kap. 16 §; Skatteverket, "Så fungerar rotavdraget"), over real invoices, payments and verifikat."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, build_invoice_registration_lines
from api.bookkeeping.rot_rut_entries import build_rot_rut_payout_lines
from api.invoices import rot_rut_payout_recognition
from api.invoices import service as invoices
from api.invoices.rot_rut_payout_recognition import DeductionShareBooked, PayoutRecognition, get_deduction_share_booked_by_payout, get_payout_recognition
from api.models.user import User
from api.skatteverket.skattekonto_booking import bokfor_skattekonto_transaction
from api.tests.banking.conftest import replica
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TWO_STEP_PAYMENT = [("1930", 8750, 0), ("3001", 0, 7000), ("2611", 0, 1750)]
PAYMENT_WITH_1513 = [("1930", 8750, 0), ("1513", 3750, 0), ("3001", 0, 10000), ("2611", 0, 2500)]
RECOGNITION_URL = f"/rot-rut/payout-requests/{REQUEST_ID}/recognition"
PAYOUT = {"paid_amount": "3750", "payment_date": "2026-10-10"}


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


class TestServiceGetPayoutRecognition:
  """api.invoices.service.get_payout_recognition: the TS result shape the skattekonto reads."""

  async def ask(self, books: Books, paid: int = 3750, requested: int = 3750) -> dict[str, Any]:
    return await invoices.get_payout_recognition(books.session, books.company, {"id": REQUEST_ID, "requested_total": requested}, paid, "2026-10-10")

  async def test_the_recognised_amount_lines_and_invoices(self, books: Books) -> None:
    await books.open()
    invoice_id, _ = await books.invoice()
    result = await self.ask(books)
    assert result["ok"]
    assert result["recognition"]["amount"] == 3750
    assert result["recognition"]["invoices"] == [{"invoiceId": str(invoice_id), "paid": 3750}]
    assert net(result["recognition"]["lines"]) == {"3001": 3000, "2611": 750}

  async def test_no_recognition_when_the_payout_clears_1513(self, books: Books) -> None:
    await books.open()
    await books.invoice(payment=PAYMENT_WITH_1513)
    assert await self.ask(books) == {"ok": True, "recognition": None}

  async def test_an_unknown_split_is_a_code(self, books: Books) -> None:
    await books.open(requested=7500)
    await books.invoice("1042")
    await books.invoice("1043")
    assert await self.ask(books, 5000, 7500) == {
      "ok": False,
      "code": "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN",
      "details": {"request_id": str(REQUEST_ID), "reason": "per_invoice_amounts_unknown"},
    }

  async def test_a_failed_read_is_an_error_and_leaves_the_transaction_usable(self, books: Books) -> None:
    await books.open()
    await books.invoice()
    result = await invoices.get_payout_recognition(books.session, books.company, {"id": REQUEST_ID, "requested_total": 3750}, 3750, "not-a-date")
    assert (result["ok"], isinstance(result["error"], DBAPIError)) == (False, True)
    assert (await self.ask(books))["ok"]


class TestSkattekontoSetOff:
  """The set-off end to end, invoicing's recognition and settlement unpatched."""

  async def test_a_kvittning_is_suggested_and_booked_as_the_payout_and_settles_the_begaran(self, books: Books) -> None:
    await books.open()
    await books.invoice()
    await books.session.execute(text("UPDATE rot_rut_payout_requests SET status = 'submitted' WHERE id = :r"), {"r": REQUEST_ID})
    row_id = uuid4()
    await books.session.execute(
      text("""
        INSERT INTO skattekonto_transactions (id, company_id, dedup_key, status, transaktionsdatum, transaktionstext, belopp_skatteverket)
        VALUES (:id, :c, 'kvittning', 'booked', '2026-10-12', 'Kvittning av utbetalning för rot- och rutarbeten', 3750)
      """),
      {"id": row_id, "c": books.company},
    )
    entry = await bokfor_skattekonto_transaction(books.session, books.company, books.user.id, str(row_id))
    lines = await books.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)"),
      {"id": str(entry["id"])},
    )
    assert net(lines.mappings().all()) == {"1630": -3750, "3001": 3000, "2611": 750}
    request = await books.session.execute(
      text("SELECT status, settlement_journal_entry_id::text FROM rot_rut_payout_requests WHERE id = :r"), {"r": REQUEST_ID}
    )
    assert tuple(request.one()) == ("paid", str(entry["id"]))


class TestPayoutRecognitionRoute:
  """GET /rot-rut/payout-requests/{id}/recognition: the read RotRutPayoutMatchDialog ran over supabase-js."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, books: Books) -> None:
    assert (await anonymous(app, "GET", f"{RECOGNITION_URL}?paid_amount=3750&payment_date=2026-10-10")).status_code == 401

  async def test_returns_the_sale_and_moms_the_settle_books(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.open()
    invoice_id, _ = await books.invoice()
    res = await client.get(RECOGNITION_URL, params=PAYOUT)
    assert res.status_code == 200
    recognition = res.json()["data"]["recognition"]
    assert (recognition["amount"], recognition["invoices"]) == (3750, [{"invoiceId": str(invoice_id), "paid": 3750}])
    assert {line["account_number"]: line["credit_amount"] for line in recognition["lines"]} == {"3001": 3000, "2611": 750}

  async def test_returns_no_recognition_under_faktureringsmetoden(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.open(method="accrual")
    await books.invoice()
    res = await client.get(RECOGNITION_URL, params=PAYOUT)
    assert (res.status_code, res.json()) == (200, {"data": {"recognition": None}})

  async def test_refuses_an_unknown_split_with_the_settles_code(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.open(requested=7500)
    await books.invoice("1042")
    await books.invoice("1043")
    res = await client.get(RECOGNITION_URL, params={**PAYOUT, "paid_amount": "5000"})
    assert res.status_code == 400
    error = res.json()["error"]
    assert (error["code"], error["details"]["reason"]) == ("ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN", "per_invoice_amounts_unknown")

  @pytest.mark.parametrize(("field", "value"), [("paid_amount", "abc"), ("paid_amount", "NaN"), ("payment_date", "2026-02-31")])
  async def test_returns_400_for_a_bad_amount_or_date(self, client: httpx.AsyncClient, books: Books, field: str, value: str) -> None:
    await books.open()
    res = await client.get(RECOGNITION_URL, params={**PAYOUT, field: value})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert list(res.json()["error"]["details"]["fields"]) == [field]

  @pytest.mark.parametrize("request_id", ["not-a-uuid", "71111111-1111-4111-8111-111111111111"])
  async def test_returns_404_for_an_unknown_begaran(self, client: httpx.AsyncClient, books: Books, request_id: str) -> None:
    await books.open()
    res = await client.get(f"/rot-rut/payout-requests/{request_id}/recognition", params=PAYOUT)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "ROT_RUT_REQUEST_NOT_FOUND")

  async def test_does_not_read_another_companys_begaran(self, client: httpx.AsyncClient, books: Books, other_user: User) -> None:
    await books.open()
    other = await make_company(books.session, other_user)
    async with replica(books.session):
      await books.session.execute(text("UPDATE rot_rut_payout_requests SET company_id = :c WHERE id = :r"), {"c": other, "r": REQUEST_ID})
    assert (await client.get(RECOGNITION_URL, params=PAYOUT)).status_code == 404
