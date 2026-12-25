"""Port of src/app/api/supplier-invoices/[id]/mark-paid/__tests__/currency.test.ts (10): "Markera betald" on a
foreign-currency supplier invoice books SEK (#2955).

The amount is entered in the invoice's currency (37.50 USD) and stays that way on the invoice and the payment row,
but the verifikat clears the SEK the invoice carries on 2440 (361.55 kr), read from the ledger by the real resolver:
the registration verifikat is a posted row here. Only the generators (and createJournalEntry for edited rows) are
`Pay` seams, as the TS mocked them; the detector answers no candidates, as its mock did. The line builders stay real,
so the preview GET and the POST are compared against the same ledger.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import engine
from api.bookkeeping import supplier_invoice_entries as entries
from api.models.user import User
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import replica
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.mark_paid_fakes import Pay, pay, registration_voucher
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, rows
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["pay"]

pytestmark = pytest.mark.asyncio

# The route plans and books through invoicing's settle-supplier-payment.
settles = pytest.mark.needs_stub("api.invoices.settle_supplier_payment.plan_supplier_settlement")

# createSupplierInvoicePaymentEntry(session, companyId, userId, invoice, paymentAmount, paymentDate,
# exchangeRateDifference, supplierName, account); createSupplierInvoiceCashEntry(..., paymentAccount, settledBankSek)
SEK_ARG = 4
FX_DIFF_ARG = 6
SETTLED_BANK_SEK_ARG = 9


async def usd_invoice(session: AsyncSession, company: UUID, user: User, *, registered: bool = True, **over: Any) -> str:
  """37.50 USD at 9.6414, registered at 361.55 kr on 2440."""
  supplier = await insert_supplier(session, company, user.id, supplier_id=str(uuid4()))
  values: dict[str, Any] = {
    "status": "approved",
    "currency": "USD",
    "exchange_rate": Decimal("9.6414"),
    "subtotal": Decimal("37.5"),
    "vat_amount": Decimal(0),
    "total": Decimal("37.5"),
    "total_sek": Decimal("361.55"),
    "remaining_amount": Decimal("37.5"),
    "paid_amount": Decimal(0),
    **over,
  }
  if registered and "registration_journal_entry_id" not in values:
    values["registration_journal_entry_id"] = await registration_voucher(session, company, user, Decimal("361.55"))
  return await insert_si(session, company, user.id, supplier_id=supplier, **values)


async def accrual(session: AsyncSession, company: UUID) -> None:
  await set_settings(session, company, accounting_method="accrual")


def url(invoice_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/mark-paid"


async def payment_rows(session: AsyncSession, invoice_id: str) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM supplier_invoice_payments WHERE supplier_invoice_id = :id", id=invoice_id)


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", url("si-1"), json={"amount": 37.5})
  assert res.status_code == 401


async def test_returns_404_when_the_invoice_is_not_in_the_company(client: httpx.AsyncClient, company: UUID, pay: Pay) -> None:
  res = await client.post(url(str(uuid4())), json={"amount": 37.5})
  assert res.status_code == 404


@settles
async def test_the_ticket_37_50_usd_clears_361_55_kr_off_2440_the_invoice_and_payment_row_stay_in_usd(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await usd_invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"amount": 37.5, "payment_date": "2026-09-15", "payment_account": "1686"})
  assert res.status_code == 200
  body = res.json()
  assert (body["status"], body["paid_amount"], body["remaining_amount"]) == ("paid", 37.5, 0)
  assert len(pay.payment_calls) == 1
  assert pay.payment_calls[0][SEK_ARG] == Decimal("361.55")
  assert pay.payment_calls[0][FX_DIFF_ARG] is None
  assert pay.payment_calls[0][8] == "1686"
  [payment] = await payment_rows(session, si)
  assert (payment["amount"], payment["currency"], payment["exchange_rate_difference"]) == (Decimal("37.5"), "USD", 0)


@settles
async def test_amount_sek_books_the_kursdifferens_and_records_it_on_the_payment_row(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await usd_invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"amount": 37.5, "amount_sek": 365})
  assert res.status_code == 200
  assert pay.payment_calls[0][SEK_ARG] == Decimal("361.55")
  assert pay.payment_calls[0][FX_DIFF_ARG] == Decimal("-3.45")
  [payment] = await payment_rows(session, si)
  assert payment["exchange_rate_difference"] == Decimal("-3.45")


@settles
async def test_preview_equals_post_the_dialog_shows_exactly_the_sek_rows_the_post_books(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await usd_invoice(session, company, user)
  await accrual(session, company)
  # The preview GET against the ledger...
  preview_res = await client.get(f"{url(si)}/preview?amount=37.5&payment_account=1686&amount_sek=365")
  assert preview_res.status_code == 200
  preview = preview_res.json()
  # ...then the POST with the same inputs against the same ledger.
  res = await client.post(url(si), json={"amount": 37.5, "amount_sek": 365, "payment_account": "1686"})
  assert res.status_code == 200

  # What the POST handed the generator, built by the generator's own builder.
  _, _, _, invoice, payment_amount, _, exchange_rate_difference, supplier_name, payment_account, *_ = pay.payment_calls[0]
  posted = entries.build_supplier_invoice_payment_lines(
    invoice,
    {"paymentAmount": payment_amount, "exchangeRateDifference": exchange_rate_difference, "supplierName": supplier_name, "paymentAccount": payment_account},
  )

  def shape(line: dict[str, Any]) -> tuple[str, float, float]:
    return (line["account_number"], float(line["debit_amount"]), float(line["credit_amount"]))

  assert [shape(line) for line in preview["lines"]] == [shape(line) for line in posted["lines"]]
  assert {shape(line) for line in preview["lines"]} == {("2440", 361.55, 0), ("1686", 0, 365), ("7960", 3.45, 0)}
  assert preview["clearing_sek"] == 361.55
  assert preview["paid_sek"] == 365


@settles
async def test_amount_sek_on_a_sek_invoice_is_a_400_and_books_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await insert_si(session, company, user.id, status="approved")
  res = await client.post(url(si), json={"amount": 100, "amount_sek": 100})
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "VALIDATION_ERROR"
  assert error["details"]["field"] == "amount_sek"
  assert pay.payment_calls == []


@pytest.mark.needs_stub("api.invoices.settle_supplier_payment.plan_supplier_settlement")
@settles
async def test_overpaying_a_foreign_invoice_is_a_400_there_is_no_sek_on_2440_behind_the_excess(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await usd_invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"amount": 40, "amount_sek": 385})
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"
  assert error["details"]["excess"] == 2.5
  assert pay.payment_calls == []
  row = await fetch_row(session, "supplier_invoices", si)
  assert row is not None and (row["status"], row["remaining_amount"]) == ("approved", Decimal("37.5"))


@settles
async def test_an_ambiguous_ledger_is_refused_with_409_before_any_voucher_is_posted(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  registration = await registration_voucher(session, company, user, Decimal("361.55"))
  # Stornoed, with no correction.
  async with replica(session):
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": registration})
  si = await usd_invoice(session, company, user, registration_journal_entry_id=registration)
  await accrual(session, company)
  res = await client.post(url(si), json={"amount": 37.5})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_SEK_UNRESOLVED"
  assert error["details"]["reason"] == "registration_voucher_not_live"
  assert pay.payment_calls == []
  row = await fetch_row(session, "supplier_invoices", si)
  assert row is not None and row["status"] == "approved"


@settles
async def test_edited_rows_are_sek_already_posted_as_given_no_ledger_read(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await usd_invoice(session, company, user)
  await accrual(session, company)

  async def find_fiscal_period(*args: Any) -> str:
    return "fp-1"

  # A ledger read would refuse: the registration verifikat is stornoed.
  async with replica(session):
    await session.execute(
      text("UPDATE journal_entries SET status = 'reversed' WHERE id = (SELECT registration_journal_entry_id FROM supplier_invoices WHERE id = :id)"), {"id": si}
    )
  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  lines = [
    {"account_number": "2440", "debit_amount": 361.55, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 361.55},
  ]
  res = await client.post(url(si), json={"amount": 37.5, "lines": lines})
  assert res.status_code == 200
  # The validated rows as given (the schema reads the amounts as Decimal).
  posted = [{**line, "debit_amount": float(line["debit_amount"]), "credit_amount": float(line["credit_amount"])} for line in pay.journal_calls[0][3]["lines"]]
  assert posted == lines
  assert pay.payment_calls == []


@settles
async def test_kontantmetoden_amount_sek_pins_the_cash_entry_to_the_sek_that_left_the_account(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await usd_invoice(session, company, user, registered=False)
  await set_settings(session, company, accounting_method="cash")
  res = await client.post(url(si), json={"amount": 37.5, "amount_sek": 365})
  assert res.status_code == 200
  assert pay.cash_calls[0][SETTLED_BANK_SEK_ARG] == 365
  assert pay.payment_calls == []
