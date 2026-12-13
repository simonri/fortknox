"""lib/bookkeeping/__tests__/invoice-cash-partial-entry.test.ts: the engine side of a pro-rata kontantmetoden installment.
createInvoiceCashPartialEntry books the lines the builder produced, and checkPriorCashRecognition refuses to book the next
installment on top of earlier payments the ledger does not show as pro-rata ones.

Both functions are invoice-entries.ts at f55bc8614 (bookkeeping.delta.21): every case is behind the pin. They are called
as the TS calls them. Accounted mocked the engine for the first (faked here the same way) and queued Supabase reads for
the second; here checkPriorCashRecognition reads real Postgres rows, seeded with posted vouchers. Three kinds of TS case
have no Postgres counterpart and are not ported: the query-shape assertions (findCalls), "reads one voucher once when
two payment rows share it" (idx_invoice_payments_je_inv_unique allows one row per voucher and invoice) and the three
"cannot be read" cases (PostgREST read errors).
"""

import importlib
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.tests.fixtures.kontantmetod_carry import CashCompany, insert_customer_invoice, next_seq, seed_cash_company, storno_entry
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, scalar
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

INVOICE_ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-entries.ts", "createInvoiceCashPartialEntry and checkPriorCashRecognition")

pytestmark = [INVOICE_ENTRIES_HEAD, pytest.mark.asyncio]


def _entries(name: str) -> Any:
  return getattr(importlib.import_module("api.bookkeeping.invoice_entries"), name)


INSTALLMENT: dict[str, Any] = {
  "description": "Kontant delbetalning kundfaktura 2026-042, Kund AB",
  "lines": [
    {"account_number": "1689", "debit_amount": 500, "credit_amount": 0},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 400},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 100},
  ],
}


def posting() -> dict[str, Any]:
  """What the door saw, for the posting port's event (read only while POSTING_EVENTS is on)."""
  return {"invoice": {"id": "inv-1", "customer_id": "cust-1", "currency": "SEK", "exchange_rate": None, "vat_treatment": "standard_25"}}


class EngineCalls:
  def __init__(self) -> None:
    self.period: str | None = "period-1"
    self.find_calls: list[tuple[Any, ...]] = []
    self.create_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []


@pytest.fixture
def engine_calls(monkeypatch: pytest.MonkeyPatch) -> EngineCalls:
  calls = EngineCalls()

  async def find_fiscal_period(*args: Any) -> str | None:
    calls.find_calls.append(args)
    return calls.period

  async def create_journal_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    calls.create_calls.append((args, kwargs))
    return {"id": "entry-1", **args[3]}

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  return calls


class TestCreateInvoiceCashPartialEntry:
  async def test_books_the_given_lines_as_a_cash_payment_of_the_invoice_on_the_payment_date(self, engine_calls: EngineCalls) -> None:
    entry = await _entries("create_invoice_cash_partial_entry")({}, "company-1", "user-1", "inv-1", INSTALLMENT, "2026-09-30", posting)

    assert entry is not None and entry["id"] == "entry-1"
    assert engine_calls.find_calls == [({}, "company-1", "2026-09-30")]
    # Through the posting port, off: the engine gets the call it always did (the ledger adapter fills commitMethod and
    # rubricVersion as undefined).
    args, kwargs = engine_calls.create_calls[0]
    assert list(args[:4]) == [
      {},
      "company-1",
      "user-1",
      {
        "fiscal_period_id": "period-1",
        "entry_date": "2026-09-30",
        "description": INSTALLMENT["description"],
        "source_type": "invoice_cash_payment",
        "source_id": "inv-1",
        "lines": INSTALLMENT["lines"],
      },
    ]
    assert all(arg is None for arg in [*args[4:], *kwargs.values()])

  async def test_returns_null_without_booking_when_no_open_period_covers_the_date(self, engine_calls: EngineCalls) -> None:
    engine_calls.period = None
    entry = await _entries("create_invoice_cash_partial_entry")({}, "company-1", "user-1", "inv-1", INSTALLMENT, "2026-09-30", posting)
    assert entry is None
    assert engine_calls.create_calls == []


EXPECTED = {"3001": 400, "2611": 100}


async def voucher(session: AsyncSession, company: CashCompany, *lines: Line) -> UUID:
  return await insert_posted_journal_entry(session, company.seeded, voucher_number=next_seq() % 1_000_000_000, lines=lines, entry_date=date(2026, 9, 15))


async def payment_row(session: AsyncSession, company: CashCompany, invoice_id: UUID, amount: Decimal | int, journal_entry_id: UUID | None) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO invoice_payments (id, user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
    VALUES (:id, :u, :c, :invoice, '2026-09-15', :amount, 'SEK', :je) RETURNING id
    """,
    id=uuid4(),
    u=company.user_id,
    c=company.company_id,
    invoice=invoice_id,
    amount=amount,
    je=journal_entry_id,
  )


async def check(session: AsyncSession, company: CashCompany, invoice_id: UUID, prior_paid: float = 500) -> dict[str, Any]:
  return await _entries("check_prior_cash_recognition")(session, company.company_id, invoice_id, prior_paid, EXPECTED)


class TestCheckPriorCashRecognition:
  async def test_accepts_earlier_installments_booked_pro_rata_settlement_legs_ignored(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    je1 = await voucher(session, company, Line("1930", debit_amount=200), Line("3001", credit_amount=160), Line("2611", credit_amount=40))
    je2 = await voucher(session, company, Line("1689", debit_amount=300), Line("3001", credit_amount=240), Line("2611", credit_amount=60))
    await payment_row(session, company, invoice_id, 200, je1)
    await payment_row(session, company, invoice_id, 300, je2)
    # Scoped to the company and the invoice: another invoice's payment row and voucher are not read.
    other_invoice = await insert_customer_invoice(session, company)
    je3 = await voucher(session, company, Line("1930", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250))
    await payment_row(session, company, other_invoice, 1250, je3)

    assert await check(session, company, invoice_id) == {"ok": True}

  async def test_refuses_a_ledger_that_recognised_the_whole_invoice_on_the_first_installment(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    je1 = await voucher(session, company, Line("1930", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250))
    await payment_row(session, company, invoice_id, 500, je1)

    assert await check(session, company, invoice_id) == {
      "ok": False,
      "reason": "prior_payments_not_pro_rata",
      "details": {
        # Account numbers are integer-like keys: they iterate in numeric order.
        "accounts": [
          {"account": "2611", "expected": 100, "booked": 250},
          {"account": "3001", "expected": 400, "booked": 1000},
        ],
      },
    }

  async def test_refuses_a_voucher_that_booked_the_revenue_on_another_account(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    # The TS's queued lines carry no debit; the 1930 leg balances the posted voucher and is ignored like any settlement.
    je1 = await voucher(session, company, Line("1930", debit_amount=500), Line("3041", credit_amount=400), Line("2611", credit_amount=100))
    await payment_row(session, company, invoice_id, 500, je1)

    result = await check(session, company, invoice_id)
    assert result["ok"] is False
    assert result["reason"] == "prior_payments_not_pro_rata"

  async def test_refuses_payment_rows_that_do_not_add_up_to_paid_amount_an_import_without_vouchers(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)

    assert await check(session, company, invoice_id) == {
      "ok": False,
      "reason": "prior_payments_untraceable",
      "details": {"payment_rows_total": 0, "paid_amount": 500},
    }

  async def test_refuses_a_payment_row_without_a_voucher(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    je1 = await voucher(session, company, Line("1930", debit_amount=200), Line("3001", credit_amount=160), Line("2611", credit_amount=40))
    await payment_row(session, company, invoice_id, 200, je1)
    await payment_row(session, company, invoice_id, 300, None)

    result = await check(session, company, invoice_id)
    assert result["ok"] is False
    assert result["reason"] == "prior_payments_untraceable"

  @pytest.mark.parametrize("label", ["reversed", "missing"])
  async def test_refuses_a_payment_row_whose_voucher_is(self, session: AsyncSession, label: str) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    lines = (Line("1930", debit_amount=500), Line("3001", credit_amount=400), Line("2611", credit_amount=100))
    if label == "reversed":
      je1 = await voucher(session, company, *lines)
      await storno_entry(session, company, je1)
    else:
      # Not among the company's vouchers: another company's.
      je1 = await voucher(session, await seed_cash_company(session), *lines)
    await payment_row(session, company, invoice_id, 500, je1)

    assert await check(session, company, invoice_id) == {"ok": False, "reason": "prior_payments_untraceable"}
