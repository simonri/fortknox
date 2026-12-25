"""Port of src/app/api/supplier-invoices/[id]/mark-paid/__tests__/route.test.ts (39): POST
/supplier-invoices/{id}/mark-paid.

The invoice, its supplier, the settings, the periods and the bank payment orders are rows; the payment generators, the
anchor, the suggestion cleanup and the bypass recorder are `Pay` seams (mark_paid_fakes). `Pay.candidates` is the
duplicate detector's answer; the six cases whose candidates come out of the detector's own sweep (the HI3G needle,
already_booked, the per-currency band) insert the bank rows and run the real one. A deferred invoice's registration
goes through the real Bokför step.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.bookkeeping.service import AccountsNotInChartError
from api.models.user import User
from api.supplier_invoices import book_service
from api.tests.banking.categorize_fakes import posted_entry, set_settings, tx
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.conftest import fetch_row, set_role
from api.tests.purchasing.mark_paid_fakes import FakeSettlement, Pay, pay, pay_real_detector
from api.tests.purchasing.si_fakes import insert_payment_order, insert_si, insert_supplier, put
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["pay", "pay_real_detector"]

pytestmark = pytest.mark.asyncio

# The route plans and books through invoicing's settle-supplier-payment.
settles = pytest.mark.needs_stub("api.invoices.settle_supplier_payment.plan_supplier_settlement")


def url(invoice_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/mark-paid"


async def invoice(session: AsyncSession, company: UUID, user: User, *, supplier_name: str = "Leverantör AB", **columns: Any) -> str:
  """makeSupplierInvoice({ status: 'approved', total: 10000, remaining_amount: 10000, paid_amount: 0, supplier })."""
  supplier = await insert_supplier(session, company, user.id, supplier_id=str(uuid4()), name=supplier_name)
  values: dict[str, Any] = {"status": "approved", "total": Decimal(10000), "remaining_amount": Decimal(10000), "paid_amount": Decimal(0), **columns}
  return await insert_si(session, company, user.id, supplier_id=supplier, **values)


async def accrual(session: AsyncSession, company: UUID) -> None:
  await set_settings(session, company, accounting_method="accrual")


async def cash(session: AsyncSession, company: UUID) -> None:
  await set_settings(session, company, accounting_method="cash")


async def remembered_account(session: AsyncSession, company: UUID) -> str | None:
  return (await session.execute(text("SELECT last_supplier_payment_account FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one()


def candidate(**over: Any) -> dict[str, Any]:
  return {
    "id": "tx-99",
    "date": "2026-05-10",
    "amount": -10000,
    "description": "Faktura Leverantör AB",
    "merchant_name": "Leverantör AB",
    "journal_entry_id": "je-99",
    "match_reason": "name_amount_exact",
    "match_confidence": 0.9,
    **over,
  }


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", url("si-1"), json={})
  assert res.status_code == 401
  assert res.json() == {"error": "Unauthorized"}


async def test_returns_404_when_invoice_not_found(client: httpx.AsyncClient, company: UUID, pay: Pay) -> None:
  res = await client.post(url("si-999"), json={})
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_NOT_FOUND"


@settles
async def test_returns_400_when_the_invoice_is_not_in_a_payable_status(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user, status="disputed")
  res = await client.post(url(si), json={})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_PAID_NOT_PAYABLE"


@settles
async def test_returns_409_si_paid_already_for_an_invoice_already_settled(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user, status="paid")
  res = await client.post(url(si), json={})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_PAID_ALREADY"


@settles
async def test_refuses_a_locked_payment_date_before_anything_books(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user)
  period = await insert_fiscal_period(session, user.id, company)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": period})
  res = await client.post(url(si), json={"payment_date": "2026-05-12"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_PAID_PERIOD_LOCKED"
  assert pay.payment_calls == []


@settles
async def test_returns_409_while_a_bank_payment_signed_for_the_invoice_is_under_way_and_books_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user, status="registered")
  order = await insert_payment_order(session, company, user, si, status="accepted", requested_execution_date=date(2026, 10, 30), provider="open_payments")
  # force is the duplicate guard's override; it never overrides this one.
  res = await client.post(url(si), json={"force": True})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_BANK_PAYMENT_UNDER_WAY"
  assert error["details"] == {"payment_order_id": order, "payment_order_status": "accepted", "requested_execution_date": "2026-10-30"}
  assert pay.payment_calls == []
  assert pay.cash_calls == []


@settles
async def test_refuses_an_amount_above_what_the_invoice_still_owes_and_books_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user, status="partially_paid", total=Decimal(2440), paid_amount=Decimal(1440), remaining_amount=Decimal(1000))
  await accrual(session, company)
  res = await client.post(url(si), json={"amount": 1500, "payment_date": "2026-05-12"})
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"
  assert (error["details"]["remaining_amount"], error["details"]["excess"]) == (1000, 500)
  assert pay.payment_calls == []


@settles
async def test_refuses_a_credit_note(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  # The database keeps a credit note out of the payable statuses; the reason still names it first.
  si = await invoice(session, company, user, status="credited", is_credit_note=True, total=Decimal(-500), remaining_amount=Decimal(500))
  await accrual(session, company)
  res = await client.post(url(si), json={"amount": 500, "payment_date": "2026-05-12"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_PAID_NOT_PAYABLE"
  assert res.json()["error"]["details"] == {"reason": "credit_note"}
  assert pay.payment_calls == []


@settles
async def test_refuses_a_payment_date_ahead_of_today(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"payment_date": "2099-01-01"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "PAYMENT_DATE_IN_FUTURE"
  assert pay.payment_calls == []


@settles
async def test_marks_as_fully_paid_with_accrual_method(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"payment_date": "2026-05-12"})
  assert res.status_code == 200
  body = res.json()
  assert body["success"] is True
  assert body["status"] == "paid"
  assert body["paid_amount"] == 10000
  assert body["remaining_amount"] == 0
  assert body["journal_entry_id"] == pay.entry_ids[0]
  assert len(pay.payment_calls) == 1
  row = await fetch_row(session, "supplier_invoices", si)
  assert row is not None and row["paid_at"] == datetime(2026, 5, 12, 12, tzinfo=UTC)
  events = pay.paid_events()
  assert len(events) == 1
  assert events[0].payload.supplier_invoice["paid_at"] == "2026-05-12T12:00:00Z"
  # #1259: full settlement retires every transaction's suggestion pointer at the invoice, with no exceptTransactionId.
  assert pay.cleared == [(str(company), "supplier_invoice", si, None)]


@settles
async def test_marks_as_partially_paid(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"amount": 5000})
  assert res.status_code == 200
  body = res.json()
  assert body["success"] is True
  assert body["status"] == "partially_paid"
  assert body["paid_amount"] == 5000
  assert body["remaining_amount"] == 5000
  # A partially paid invoice is still matchable, and supplier_invoice.paid means fully paid.
  assert pay.cleared == []
  assert pay.paid_events() == []


@settles
async def test_uses_cash_method_journal_entry_when_configured(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await put(
    session,
    "supplier_invoice_items",
    {
      "supplier_invoice_id": si,
      "sort_order": 0,
      "description": "Material",
      "quantity": 10,
      "unit": "st",
      "unit_price": 800,
      "line_total": 8000,
      "account_number": "4010",
      "vat_rate": 0.25,
      "vat_amount": 2000,
    },
  )
  await cash(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 200
  assert res.json()["journal_entry_id"] == pay.entry_ids[0]
  assert len(pay.cash_calls) == 1
  assert [item["description"] for item in pay.cash_calls[0][4]] == ["Material"]
  assert pay.payment_calls == []


@settles
async def test_rejects_a_cash_method_partial_payment_on_a_never_booked_supplier_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user)
  await cash(session, company)
  res = await client.post(url(si), json={"amount": 4000})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CASH_PARTIAL_UNSUPPORTED"
  assert pay.cash_calls == []
  assert pay.payment_calls == []
  # The guard is skipped on partials.
  assert pay.detector_calls == []


@settles
async def test_rejects_completing_a_previously_part_paid_never_booked_cash_supplier_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user, status="partially_paid", remaining_amount=Decimal(6000), paid_amount=Decimal(4000))
  await cash(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CASH_PARTIAL_UNSUPPORTED"
  assert pay.cash_calls == []
  # The duplicate guard is last, so a warning never hides a refusal.
  assert pay.detector_calls == []


@settles
async def test_cash_method_anchors_the_invoice_document_to_a_posted_verifikat(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user)
  await cash(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 200
  assert res.json()["journal_entry_id"] == pay.entry_ids[0]
  # The cash entry is the ONLY booking (BFL 5 kap 6 §); which verifikat the helper picks is its own tests' business.
  assert [call[1:] for call in pay.anchor_calls] == [(company, si)]


@settles
async def test_accrual_method_still_delegates_the_anchor_check(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user, registration_journal_entry_id=str(await posted_entry(session, company, user)))
  await accrual(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 200
  assert len(pay.payment_calls) == 1
  assert [call[1:] for call in pay.anchor_calls] == [(company, si)]


@settles
async def test_returns_500_when_journal_entry_creation_fails(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  pay.entry_answer = RuntimeError("Period locked")
  res = await client.post(url(si), json={})
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_PAID_FAILED"
  row = await fetch_row(session, "supplier_invoices", si)
  assert row is not None and row["status"] == "approved"


@settles
async def test_returns_409_si_paid_likely_duplicate_when_an_unlinked_transaction_matches(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  pay.candidates = [candidate()]
  res = await client.post(url(si), json={})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_LIKELY_DUPLICATE"
  assert len(error["details"]["candidates"]) == 1
  assert pay.payment_calls == []
  # The detector is handed the payment in the invoice's currency and the supplier's name.
  params = pay.detector_calls[0]
  assert params["companyId"] == str(company)
  assert params["paymentAmount"] == 10000
  assert params["invoice"]["supplier_name"] == "Leverantör AB"
  assert params["invoice"]["currency"] == "SEK"


@settles
async def test_issue_2299_flags_the_row_whose_description_is_the_abbreviated_bank_text_hi3g(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await invoice(session, company, user, supplier_name="Hi3G Access AB", total=Decimal(1249), remaining_amount=Decimal(1249))
  bank_row = await tx(session, company, user, amount=-1249, tx_date=date(2026, 9, 1), description="HI3G", merchant_name=None, is_business=True)
  await accrual(session, company)
  res = await client.post(url(si), json={"payment_date": "2026-09-01"})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_LIKELY_DUPLICATE"
  assert [[c["id"], c["match_reason"]] for c in error["details"]["candidates"]] == [[str(bank_row), "name_amount_fuzzy"]]
  assert pay_real_detector.payment_calls == []


@settles
async def test_surfaces_a_bank_row_already_booked_as_an_expense_as_already_booked(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  # Booked straight from the bank row, then the invoice registered and paid on top of it: the remedy is a rättelse.
  si = await invoice(session, company, user, supplier_name="Hi3G Access AB", total=Decimal(1249), remaining_amount=Decimal(1249))
  booked = str(await posted_entry(session, company, user))
  bank_row = await tx(
    session, company, user, amount=-1249, tx_date=date(2026, 8, 28), description="HI3G", merchant_name=None, journal_entry_id=booked, is_business=True
  )
  await accrual(session, company)
  res = await client.post(url(si), json={"payment_date": "2026-09-01"})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_LIKELY_DUPLICATE"
  assert len(error["details"]["candidates"]) == 1
  assert error["details"]["candidates"][0]["id"] == str(bank_row)
  assert error["details"]["candidates"][0]["match_reason"] == "already_booked"
  assert error["details"]["candidates"][0]["journal_entry_id"] == booked
  assert pay_real_detector.payment_calls == []


@settles
async def test_an_invoice_whose_supplier_has_no_resolved_name_skips_the_guard_and_books(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  # The detector logs the skip and answers [] without a needle.
  si = await invoice(session, company, user, supplier_name="")
  await accrual(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert pay.detector_calls[0]["invoice"]["supplier_name"] == ""


# ── Duplicate-guard currency: the ±2 % band and the column it is applied to must share a unit. remaining_amount is
# the invoice's currency, transactions.amount the bank row's; at ~11,50 SEK/EUR a EUR band on a kronor column is off
# by a factor of eleven.


async def eur_invoice(session: AsyncSession, company: UUID, user: User, **over: Any) -> str:
  values: dict[str, Any] = {
    "currency": "EUR",
    "total": Decimal(1000),
    "total_sek": Decimal(11500),
    "exchange_rate": Decimal("11.5"),
    "remaining_amount": Decimal(1000),
    **over,
  }
  return await invoice(session, company, user, **values)


def today() -> date:
  return datetime.now(UTC).date()


async def bank_row(session: AsyncSession, company: UUID, user: User, **over: Any) -> UUID:
  values: dict[str, Any] = {
    "amount": -1000,
    "description": "Betalning Leverantör AB",
    "merchant_name": "Leverantör AB",
    "currency": "SEK",
    "is_business": True,
    **over,
  }
  return await tx(session, company, user, tx_date=today(), **values)


@settles
async def test_eur_invoice_a_1000_sek_bank_row_is_not_treated_as_the_payment_for_1000_eur(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await eur_invoice(session, company, user)
  await bank_row(session, company, user, amount=-1000)
  await accrual(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert len(pay_real_detector.payment_calls) == 1


@settles
async def test_eur_invoice_with_a_rate_the_11500_sek_bank_row_that_paid_it_is_flagged(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await eur_invoice(session, company, user)
  row = await bank_row(session, company, user, amount=-11500)
  await accrual(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_LIKELY_DUPLICATE"
  assert [c["id"] for c in error["details"]["candidates"]] == [str(row)]
  assert pay_real_detector.payment_calls == []


@settles
async def test_eur_invoice_with_no_stored_rate_kronor_rows_are_excluded_never_compared_raw(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await eur_invoice(session, company, user, total_sek=None, exchange_rate=None)
  await bank_row(session, company, user, amount=-1000)
  await accrual(session, company)
  res = await client.post(url(si), json={})
  # Past the guard, the 2440 clearing has no SEK to clear (no rate, no registration verifikat, #2955).
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_FX_RATE_MISSING"
  assert pay_real_detector.payment_calls == []


@settles
async def test_eur_invoice_a_1000_eur_bank_row_still_matches_in_its_own_currency(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await eur_invoice(session, company, user)
  await bank_row(session, company, user, amount=-1000, currency="EUR", amount_sek=-11500)
  await accrual(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_PAID_LIKELY_DUPLICATE"


@settles
async def test_proceeds_when_force_is_true_even_with_candidates_present_and_records_the_bypass(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user, supplier_name="Hi3G Access AB", supplier_invoice_number="LF-7")
  await accrual(session, company)
  pay.candidates = [candidate()]
  res = await client.post(url(si), json={"force": True, "payment_date": "2026-05-12", "payment_account": "1930"})
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert res.json()["status"] == "paid"
  assert len(pay.payment_calls) == 1
  # force skips the blocking guard
  assert pay.detector_calls == []
  # BFNAR 2013:2 p. 9.16: the override leaves a durable record naming the voucher it produced.
  assert len(pay.bypass_calls) == 1
  recorded = pay.bypass_calls[0]
  assert recorded["companyId"] == str(company)
  assert {k: recorded["invoice"][k] for k in ("id", "supplier_invoice_number", "supplier_name")} == {
    "id": si,
    "supplier_invoice_number": "LF-7",
    "supplier_name": "Hi3G Access AB",
  }
  assert recorded["paymentAmount"] == 10000
  assert recorded["paymentDate"] == "2026-05-12"
  assert recorded["paymentAccount"] == "1930"
  assert recorded["journalEntryId"] == pay.entry_ids[0]
  assert recorded["actor"] == {"user_id": str(user.id), "actor_type": "user"}
  assert await remembered_account(session, company) == "1930"


@settles
async def test_pays_for_a_member_and_leaves_the_remembered_account_alone_it_is_a_company_setting(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user, supplier_name="Hi3G Access AB")
  await accrual(session, company)
  await set_role(session, company, user.id, "member")
  res = await client.post(url(si), json={"force": True, "payment_date": "2026-05-12", "payment_account": "1930"})
  assert res.status_code == 200
  assert await remembered_account(session, company) is None


@settles
async def test_force_on_a_partial_payment_records_nothing(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"force": True, "amount": 3000})
  assert res.status_code == 200
  assert res.json()["status"] == "partially_paid"
  assert pay.bypass_calls == []


@settles
async def test_skips_duplicate_guard_on_partial_payment(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  pay.candidates = [candidate()]
  res = await client.post(url(si), json={"amount": 3000})
  assert res.status_code == 200
  assert res.json()["status"] == "partially_paid"
  assert pay.detector_calls == []


@settles
async def test_emits_supplier_invoice_paid_event(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 200
  events = pay.paid_events()
  assert len(events) == 1
  assert events[0].payload.user_id == str(user.id)
  assert events[0].payload.payment_amount == 10000


# ── A deferred invoice paid before Bokför (defer_invoice_booking): the Bokför step runs for real, over the engine seam.


async def deferred(session: AsyncSession, company: UUID, user: User, *, lines: list[tuple[str, str]] | None = None, **columns: Any) -> str:
  """An unbooked invoice of a company that books in a separate step, dated in the open year 2026."""
  si = await invoice(session, company, user, **{"invoice_date": date(2026, 5, 2), "subtotal": Decimal(8000), "vat_amount": Decimal(2000), **columns})
  for index, (net, vat) in enumerate(lines or [("8000", "2000")]):
    await put(
      session,
      "supplier_invoice_items",
      {
        "supplier_invoice_id": si,
        "sort_order": index,
        "description": "Material",
        "quantity": 1,
        "unit": "st",
        "unit_price": net,
        "line_total": net,
        "account_number": "6110",
        "vat_rate": 0.25 if vat != "0" else 0,
        "vat_amount": vat,
      },
    )
  await set_settings(session, company, accounting_method="accrual", defer_invoice_booking=True)
  await insert_fiscal_period(session, user.id, company)
  return si


async def nothing_written(session: AsyncSession, si: str) -> bool:
  row = await fetch_row(session, "supplier_invoices", si)
  payments = (await session.execute(text("SELECT count(*) FROM supplier_invoice_payments WHERE supplier_invoice_id = :id"), {"id": si})).scalar_one()
  return row is not None and (row["status"], row["registration_journal_entry_id"], payments) == ("approved", None, 0)


@settles
async def test_deferred_books_the_registration_first_then_the_payment_against_its_2440(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await deferred(session, company, user)
  res = await client.post(url(si), json={"payment_date": "2026-05-12"})
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["status"] == "paid"
  # The registration posts before the payment, and the payment clears 2440.
  assert [body["registration_journal_entry_id"], body["journal_entry_id"]] == pay.entry_ids
  assert pay.journal_calls[0][3]["source_type"] == "supplier_invoice_registered"
  row = await fetch_row(session, "supplier_invoices", si)
  assert row is not None and str(row["registration_journal_entry_id"]) == pay.entry_ids[0]
  assert pay.payment_calls[0][4] == 10000
  assert pay.cash_calls == []


@settles
async def test_deferred_refuses_the_payment_with_the_bokfor_code_when_the_registration_is_refused(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  # The invoice is dated in a locked year, the payment in an open one.
  si = await deferred(session, company, user, invoice_date=date(2025, 3, 2))
  period = await insert_fiscal_period(session, user.id, company, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": period})
  res = await client.post(url(si), json={"payment_date": "2026-05-12"})
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "PERIOD_LOCKED"
  assert (error["details"]["registration_first"], error["details"]["invoice_date"]) == (True, "2025-03-02")
  assert pay.journal_calls == []
  assert pay.payment_calls == []
  assert await nothing_written(session, si)


async def refuse_bokfor(monkeypatch: pytest.MonkeyPatch, outcome: OperationOutcome, *, dry_run: bool) -> None:
  """The Bokför step answers `outcome` for its dry run, or for the booking."""
  book = book_service.book_supplier_invoice

  async def refusing(ctx: Any, invoice_id: str, **options: Any) -> OperationOutcome:
    return outcome if options.get("dry_run", False) is dry_run else await book(ctx, invoice_id, **options)

  monkeypatch.setattr(book_service, "book_supplier_invoice", refusing)


@settles
async def test_deferred_answers_a_typed_bookkeeping_error_from_the_registration_builder_with_its_own_code(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await deferred(session, company, user)
  await refuse_bokfor(monkeypatch, OperationOutcome(ok=False, code="SI_BOOK_FAILED", error=AccountsNotInChartError(["6110"])), dry_run=True)
  res = await client.post(url(si), json={"payment_date": "2026-05-12"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "ACCOUNTS_NOT_IN_CHART"
  assert pay.payment_calls == []


@settles
async def test_deferred_books_no_payment_when_the_bokfor_step_refuses_at_commit(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await deferred(session, company, user)
  await refuse_bokfor(monkeypatch, OperationOutcome(ok=False, code="SI_BOOK_CONFLICT"), dry_run=False)
  res = await client.post(url(si), json={"payment_date": "2026-05-12"})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_BOOK_CONFLICT"
  assert pay.payment_calls == []
  assert await nothing_written(session, si)


@settles
@pytest.mark.parametrize(
  ("lines", "code"),
  [
    ([("2440", 10000, 0), ("1930", 0, 9000)], "INVOICE_PAID_LINES_UNBALANCED"),
    # Balances only before each line is rounded.
    ([("2440", 100.004, 0), ("6570", 100.004, 0), ("1930", 0, 200.01)], "INVOICE_PAID_LINES_UNBALANCED"),
    # An account the engine cannot resolve.
    ([("2440", 10000, 0), ("8022", 0, 10000)], "ACCOUNTS_NOT_IN_CHART"),
  ],
)
async def test_deferred_refuses_edited_rows_before_the_registration_is_booked(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay, lines: list[tuple[str, float, float]], code: str
) -> None:
  si = await deferred(session, company, user)
  rows = [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines]
  res = await client.post(url(si), json={"payment_date": "2026-05-12", "lines": rows})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == code
  assert pay.journal_calls == []
  assert pay.payment_calls == []
  assert await nothing_written(session, si)


@settles
async def test_deferred_a_foreign_invoice_clears_the_sek_the_registration_credits_not_the_invoice_rate(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  # Per-line rounding: three lines of 33.33/33.33/33.34 EUR at 11.401 credit 2440 with 1 140.11, not 100 x 11.401 = 1 140.10.
  si = await deferred(
    session,
    company,
    user,
    lines=[("33.33", "0"), ("33.33", "0"), ("33.34", "0")],
    currency="EUR",
    exchange_rate=Decimal("11.401"),
    subtotal=Decimal(100),
    vat_amount=Decimal(0),
    total=Decimal(100),
    remaining_amount=Decimal(100),
  )
  res = await client.post(url(si), json={"payment_date": "2026-05-12", "amount_sek": 1130, "force": True})
  assert res.status_code == 200, res.text
  args = pay.payment_calls[0]
  assert Decimal(str(args[4])) == Decimal("1140.11")
  # kursvinst: 1 140.11 cleared less the 1 130 paid
  assert Decimal(str(args[6])) == Decimal("10.11")


@settles
async def test_deferred_an_invoice_that_needs_nothing_booked_first_pays_with_no_registration_id(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"payment_date": "2026-05-12"})
  assert res.status_code == 200
  assert res.json()["journal_entry_id"] == pay.entry_ids[0]
  assert "registration_journal_entry_id" not in res.json()


# ── The door itself, over a settlement of its own (invoicing's is a stub)


async def test_the_door_hands_the_request_to_the_settlement_and_answers_its_result(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  settlement = FakeSettlement(monkeypatch)
  res = await client.post(url(si), json={"amount": 1000, "payment_date": "2026-05-12", "payment_account": "1940", "notes": "Delbetalning", "force": True})
  assert res.status_code == 200
  assert res.json() == {"success": True, "status": "paid", "paid_amount": 1000, "remaining_amount": 0, "journal_entry_id": "je-1"}
  [input_] = settlement.inputs
  assert {k: v for k, v in input_.items() if v is not None} == {
    "amount": 1000,
    "payment_date": "2026-05-12",
    "payment_account": "1940",
    "notes": "Delbetalning",
    "force": True,
  }
  assert settlement.booked == [(si, {"user_id": str(user.id), "actor_type": "user"})]
  # An owner's choice is remembered for the next dialog.
  assert await remembered_account(session, company) == "1940"


async def test_the_door_names_the_registration_it_booked_first_and_its_warnings(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  settlement = FakeSettlement(monkeypatch)
  settlement.result["registration_journal_entry_id"] = "je-registration"
  settlement.warnings = [{"code": "ACCRUAL_PARTIAL", "message_sv": "Kontrollera periodiseringen.", "message_en": "Check the accrual."}]
  body = (await client.post(url(si), json={})).json()
  assert body["registration_journal_entry_id"] == "je-registration"
  assert body["warnings"] == [{"code": "ACCRUAL_PARTIAL", "message": "Kontrollera periodiseringen."}]
  # No account named: the setting is not touched.
  assert await remembered_account(session, company) is None


async def test_the_door_pays_for_a_member_without_keeping_the_account(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  await set_role(session, company, user.id, "member")
  FakeSettlement(monkeypatch)
  assert (await client.post(url(si), json={"payment_account": "1940"})).status_code == 200
  assert await remembered_account(session, company) is None


async def test_the_door_answers_a_refused_plan_and_a_refused_booking(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  settlement = FakeSettlement(monkeypatch)
  settlement.booking_refusal = OperationOutcome(ok=False, code="SI_PAID_ALREADY", details={"reason": "race"})
  res = await client.post(url(si), json={"payment_account": "1940"})
  assert (res.status_code, res.json()["error"]["code"], res.json()["error"]["details"]) == (409, "SI_PAID_ALREADY", {"reason": "race"})
  settlement.refusal = OperationOutcome(ok=False, code="SI_PAID_LIKELY_DUPLICATE", details={"candidates": [candidate()]})
  res = await client.post(url(si), json={"payment_account": "1940"})
  assert (res.status_code, res.json()["error"]["code"]) == (409, "SI_PAID_LIKELY_DUPLICATE")
  assert len(settlement.booked) == 1
  assert await remembered_account(session, company) is None
