"""Port of src/app/api/supplier-invoices/[id]/mark-paid/__tests__/route.test.ts (23): POST
/supplier-invoices/{id}/mark-paid.

The invoice, its supplier and the settings are rows; the payment generators, the anchor, the suggestion cleanup and
the bypass recorder are `Pay` seams (mark_paid_fakes). The 17 orchestration cases run now over `Pay.candidates`, the
detector's answer while invoicing's findDuplicatePaymentCandidatesForSupplierInvoice is a stub. The six cases whose
expected candidates come out of the detector's own sweep (the HI3G needle, already_booked, the per-currency band)
insert the bank rows and are needs_stub on that detector.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, set_settings, tx
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.mark_paid_fakes import Pay, pay, pay_real_detector
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, put
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["pay", "pay_real_detector"]

pytestmark = pytest.mark.asyncio

DETECTOR = "api.invoices.service.find_duplicate_payment_candidates_for_supplier_invoice"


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


async def test_returns_400_when_invoice_is_in_wrong_status(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user, status="paid")
  res = await client.post(url(si), json={})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_PAID_NOT_PAYABLE"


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


async def test_rejects_completing_a_previously_part_paid_never_booked_cash_supplier_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user, status="partially_paid", remaining_amount=Decimal(6000), paid_amount=Decimal(4000))
  await cash(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CASH_PARTIAL_UNSUPPORTED"
  assert pay.cash_calls == []
  # Full-remaining payment: the duplicate guard ran.
  assert len(pay.detector_calls) == 1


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


async def test_accrual_method_still_delegates_the_anchor_check(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user, registration_journal_entry_id=str(await posted_entry(session, company, user)))
  await accrual(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 200
  assert len(pay.payment_calls) == 1
  assert [call[1:] for call in pay.anchor_calls] == [(company, si)]


async def test_returns_500_when_journal_entry_creation_fails(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  pay.entry_answer = RuntimeError("Period locked")
  res = await client.post(url(si), json={})
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_PAID_FAILED"
  row = await fetch_row(session, "supplier_invoices", si)
  assert row is not None and row["status"] == "approved"


async def test_returns_409_si_paid_likely_duplicate_when_an_unlinked_transaction_matches(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay
) -> None:
  si = await invoice(session, company, user)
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


@pytest.mark.needs_stub(DETECTOR)
async def test_issue_2299_flags_the_row_whose_description_is_the_abbreviated_bank_text_hi3g(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await invoice(session, company, user, supplier_name="Hi3G Access AB", total=Decimal(1249), remaining_amount=Decimal(1249))
  bank_row = await tx(session, company, user, amount=-1249, tx_date=date(2026, 9, 1), description="HI3G", merchant_name=None)
  res = await client.post(url(si), json={"payment_date": "2026-09-01"})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_LIKELY_DUPLICATE"
  assert [[c["id"], c["match_reason"]] for c in error["details"]["candidates"]] == [[str(bank_row), "name_amount_fuzzy"]]
  assert pay_real_detector.payment_calls == []


@pytest.mark.needs_stub(DETECTOR)
async def test_surfaces_a_bank_row_already_booked_as_an_expense_as_already_booked(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  # Booked straight from the bank row, then the invoice registered and paid on top of it: the remedy is a rättelse.
  si = await invoice(session, company, user, supplier_name="Hi3G Access AB", total=Decimal(1249), remaining_amount=Decimal(1249))
  booked = str(await posted_entry(session, company, user))
  bank_row = await tx(session, company, user, amount=-1249, tx_date=date(2026, 8, 28), description="HI3G", merchant_name=None, journal_entry_id=booked)
  res = await client.post(url(si), json={"payment_date": "2026-09-01"})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_LIKELY_DUPLICATE"
  assert len(error["details"]["candidates"]) == 1
  assert error["details"]["candidates"][0]["id"] == str(bank_row)
  assert error["details"]["candidates"][0]["match_reason"] == "already_booked"
  assert error["details"]["candidates"][0]["journal_entry_id"] == booked
  assert pay_real_detector.payment_calls == []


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
  values: dict[str, Any] = {"amount": -1000, "description": "Betalning Leverantör AB", "merchant_name": "Leverantör AB", "currency": "SEK", **over}
  return await tx(session, company, user, tx_date=today(), **values)


@pytest.mark.needs_stub(DETECTOR)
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


@pytest.mark.needs_stub(DETECTOR)
async def test_eur_invoice_with_a_rate_the_11500_sek_bank_row_that_paid_it_is_flagged(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await eur_invoice(session, company, user)
  row = await bank_row(session, company, user, amount=-11500)
  res = await client.post(url(si), json={})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_LIKELY_DUPLICATE"
  assert [c["id"] for c in error["details"]["candidates"]] == [str(row)]
  assert pay_real_detector.payment_calls == []


@pytest.mark.needs_stub(DETECTOR)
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


@pytest.mark.needs_stub(DETECTOR)
async def test_eur_invoice_a_1000_eur_bank_row_still_matches_in_its_own_currency(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay_real_detector: Pay
) -> None:
  si = await eur_invoice(session, company, user)
  await bank_row(session, company, user, amount=-1000, currency="EUR", amount_sek=-11500)
  res = await client.post(url(si), json={})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_PAID_LIKELY_DUPLICATE"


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


async def test_force_on_a_partial_payment_records_nothing(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={"force": True, "amount": 3000})
  assert res.status_code == 200
  assert res.json()["status"] == "partially_paid"
  assert pay.bypass_calls == []


async def test_skips_duplicate_guard_on_partial_payment(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  pay.candidates = [candidate()]
  res = await client.post(url(si), json={"amount": 3000})
  assert res.status_code == 200
  assert res.json()["status"] == "partially_paid"
  assert pay.detector_calls == []


async def test_emits_supplier_invoice_paid_event(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, pay: Pay) -> None:
  si = await invoice(session, company, user)
  await accrual(session, company)
  res = await client.post(url(si), json={})
  assert res.status_code == 200
  events = pay.paid_events()
  assert len(events) == 1
  assert events[0].payload.user_id == str(user.id)
  assert events[0].payload.payment_amount == 10000
