"""Port of src/lib/invoices/__tests__/supplier-invoice-payment-row.test.ts (5): the row read back from the database where
the TS captured the insert, and conftest's `refuse` where it queued an error."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.invoices.supplier_invoice_payment_row import record_supplier_invoice_payment_row, remove_supplier_invoice_payment_row
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, tx
from api.tests.invoicing.conftest import refuse
from api.tests.purchasing.si_fakes import insert_si
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def params(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  si = await insert_si(session, company, user.id, currency="USD", paid_amount=Decimal(100), status="partially_paid")
  return {
    "userId": user.id,
    "companyId": company,
    "invoice": {"id": si, "currency": "USD", "paid_amount": 100},
    "paymentDate": "2026-09-15",
    "newPaidAmount": 137.5,
    "journalEntryId": await posted_entry(session, company, user),
    "linkBasis": {"basis": "user_created"},
  }


async def rows(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  read = await session.execute(text("SELECT * FROM supplier_invoice_payments WHERE company_id = :c"), {"c": company})
  return [dict(row) for row in read.mappings()]


class TestRecordSupplierInvoicePaymentRow:
  async def test_stores_the_debt_settled_in_the_invoice_currency_and_why_the_link_exists(self, session: AsyncSession, company: UUID, user: User) -> None:
    given = await params(session, company, user)
    bank_row = await tx(session, company, user)
    result = await record_supplier_invoice_payment_row(
      session, {**given, "transactionId": bank_row, "exchangeRateDifference": Decimal("-3.45"), "notes": "Delbetalning"}
    )
    [row] = await rows(session, company)
    assert result == {"ok": True, "id": str(row["id"])}
    expected = {
      "user_id": user.id,
      "company_id": company,
      "supplier_invoice_id": UUID(given["invoice"]["id"]),
      "payment_date": date(2026, 9, 15),
      "amount": Decimal("37.5"),
      "currency": "USD",
      "exchange_rate_difference": Decimal("-3.45"),
      "journal_entry_id": given["journalEntryId"],
      "transaction_id": bank_row,
      "notes": "Delbetalning",
      "link_basis": "user_created",
      "link_evidence": None,
    }
    assert {key: row[key] for key in expected} == expected

  async def test_defaults_what_a_manual_row_has_none_of(self, session: AsyncSession, company: UUID, user: User) -> None:
    given = await params(session, company, user)
    await record_supplier_invoice_payment_row(session, {**given, "invoice": {"id": given["invoice"]["id"], "paid_amount": None}})
    [row] = await rows(session, company)
    assert (row["amount"], row["currency"], row["exchange_rate_difference"], row["transaction_id"], row["notes"]) == (Decimal("137.5"), "SEK", 0, None, None)

  async def test_hands_the_sqlstate_back_23505_means_this_row_already_pays_this_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    given = {**await params(session, company, user), "transactionId": await tx(session, company, user)}
    assert (await record_supplier_invoice_payment_row(session, given))["ok"]
    again = await record_supplier_invoice_payment_row(session, given)
    assert (again["ok"], again["code"]) == (False, "23505")
    assert "duplicate key" in again["error"]
    assert len(await rows(session, company)) == 1


class TestRemoveSupplierInvoicePaymentRow:
  async def test_deletes_the_row_from_the_supplier_table_in_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    recorded = await record_supplier_invoice_payment_row(session, await params(session, company, user))
    await remove_supplier_invoice_payment_row(session, uuid4(), recorded["id"])
    assert len(await rows(session, company)) == 1
    assert await remove_supplier_invoice_payment_row(session, company, recorded["id"]) is True
    assert await rows(session, company) == []

  async def test_logs_a_failed_rollback_and_never_raises(self, session: AsyncSession, company: UUID, user: User) -> None:
    recorded = await record_supplier_invoice_payment_row(session, await params(session, company, user))
    async with refuse(session, "supplier_invoice_payments", "DELETE", "permission denied"):
      with structlog.testing.capture_logs() as logs:
        assert await remove_supplier_invoice_payment_row(session, company, recorded["id"]) is False
    [entry] = [e for e in logs if "stranded" in e["event"]]
    assert (entry["log_level"], entry["error"]) == ("error", "permission denied")
    assert (entry["companyId"], entry["invoicePaymentId"], entry["table"]) == (str(company), recorded["id"], "supplier_invoice_payments")
