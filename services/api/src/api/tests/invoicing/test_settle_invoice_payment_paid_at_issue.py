"""Port of src/lib/invoices/__tests__/settle-invoice-payment-paid-at-issue.test.ts (9): the verifikat a kontantfaktura
(paid at issue, crm#1281) actually posts through settle_invoice_payment.

The TS mocked the engine and read the input it was handed; here the engine posts and the cases read the verifikat back.
The sale-first rule has its own suites, so as in the TS no invoice needs its sale booked first."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.rows import pg_row
from api.invoices import sale_first
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, insert_items
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Line = tuple[str, float, float]


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.session, self.company, self.user, self.period = session, company, user, period
    self.registration: UUID | None = None

  async def issued(self, *, booked: bool = False) -> dict[str, Any]:
    """issuedUnbooked: a just-issued faktura of 1 000 kr + 25 % moms, without a verifikat unless `booked`."""
    if booked:
      lines = [("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)]
      self.registration, _ = await insert_entry(self.session, self.company, self.user.id, self.period, lines, entry_date=date(2026, 10, 17), voucher_number=900)
    invoice_id = await insert_invoice(
      self.session,
      self.company,
      self.user.id,
      status="sent",
      invoice_number="1042",
      customer_id=await insert_customer(self.session, self.company, self.user.id, "Kund AB"),
      invoice_date=date(2026, 10, 17),
      due_date=date(2026, 11, 16),
      subtotal=1000,
      vat_amount=250,
      total=1250,
      remaining_amount=1250,
      paid_amount=0,
      journal_entry_id=self.registration,
    )
    item = {"description": "Konsulttimme", "quantity": 1, "unit": "st", "unit_price": 1000, "line_total": 1000, "vat_rate": 25, "vat_amount": 250}
    await insert_items(self.session, invoice_id, [item])
    row = (await self.session.execute(text("SELECT * FROM invoices WHERE id = :i"), {"i": invoice_id})).mappings().one()
    items = (await self.session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :i"), {"i": invoice_id})).mappings().all()
    return {**pg_row(row), "items": [pg_row(i) for i in items], "customer": {"name": "Kund AB"}}

  async def settle(self, method: str, invoice: dict[str, Any], *, recognize_sale: bool = True, account: str = "1940", amount: float = 1250) -> dict[str, Any]:
    return await settle_invoice_payment(
      self.session,
      self.company,
      self.user.id,
      invoice=invoice,
      payment_amount_in_invoice_currency=amount,
      payment_date="2026-10-17",
      accounting_method=method,
      entity_type="enskild_firma",
      settlement_account_number=account,
      payment_source="manual",
      recognize_sale_at_payment=recognize_sale,
    )

  async def entries(self) -> list[Any]:
    """The verifikat posted by the settle: the invoice's own registration left out."""
    rows = await self.session.execute(
      text("SELECT * FROM journal_entries WHERE company_id = :c AND id IS DISTINCT FROM CAST(:r AS uuid)"), {"c": self.company, "r": self.registration}
    )
    return list(rows.mappings())

  async def posted(self) -> tuple[Any, list[Line]]:
    [entry] = await self.entries()
    assert entry["status"] == "posted"
    rows = await self.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY account_number"),
      {"e": entry["id"]},
    )
    return entry, [(r.account_number, float(r.debit_amount), float(r.credit_amount)) for r in rows]


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  async def not_required(*_args: Any, **_kwargs: Any) -> Any:
    return sale_first.SALE_FIRST_NOT_REQUIRED

  monkeypatch.setattr(sale_first, "plan_sale_before_settlement", not_required)
  return World(session, company, user, await insert_period(session, company, user.id))


class TestKontantfaktura:
  # 1940 is cash or bank; a card or Klarna sale (crm#2324) is a claim on the provider until the payout: the same one
  # verifikat with that claim (1686, 1517) as the debit.
  @pytest.mark.parametrize("account", ["1940", "1686", "1517"])
  @pytest.mark.parametrize("method", ["accrual", "cash"])
  async def test_books_one_cash_verifikat_debit_against_revenue_and_output_vat_no_1510(self, w: World, method: str, account: str) -> None:
    if account == "1517":
      # A store's claim account: not in the BAS set the engine adds on demand.
      await insert_account(w.session, w.company, w.user.id, account)
    invoice = await w.issued()
    result = await w.settle(method, invoice, account=account)
    entry, lines = await w.posted()
    assert (result["ok"], result["newStatus"], result["newRemaining"], result["journalEntryId"]) == (True, "paid", 0, str(entry["id"]))
    assert (entry["entry_date"], entry["source_type"], str(entry["source_id"])) == (date(2026, 10, 17), "invoice_cash_payment", invoice["id"])
    assert lines == [(account, 1250, 0), ("2611", 0, 250), ("3001", 0, 1000)]

  async def test_regression_without_the_flag_a_faktureringsmetoden_payment_still_clears_1510(self, w: World) -> None:
    result = await w.settle("accrual", await w.issued(), recognize_sale=False)
    assert (result["ok"], result["newStatus"]) == (True, "paid")
    entry, lines = await w.posted()
    assert entry["source_type"] == "invoice_paid"
    assert lines == [("1510", 0, 1250), ("1940", 1250, 0)]

  async def test_never_books_the_sale_twice_an_invoice_with_its_own_verifikat_clears_1510_even_with_the_flag(self, w: World) -> None:
    result = await w.settle("accrual", await w.issued(booked=True))
    assert result["ok"] is True, result
    entry, lines = await w.posted()
    assert entry["source_type"] == "invoice_paid"
    assert [account for account, _, _ in lines] == ["1510", "1940"]

  async def test_refuses_a_part_payment_under_faktureringsmetoden_too_the_cash_entry_books_the_whole_invoice(self, w: World) -> None:
    result = await w.settle("accrual", await w.issued(), account="1930", amount=500)
    assert (result["ok"], result["code"]) == (False, "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED")
    assert await w.entries() == []
