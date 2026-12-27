"""Port of src/lib/invoices/__tests__/supplier-voucher-unlink.test.ts (8). The unlink runs the ported RPC against real rows
(its rules have their own suite, tests/purchasing/test_pg_unlink_supplier_invoice_voucher.py); only the answers the TS
queued from a failing or empty RPC are faked. unlinkable_payment_ids reads real verifikat."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.supplier_voucher_unlink import unlink_supplier_invoice_from_voucher, unlinkable_payment_ids
from api.models.user import User
from api.supplier_invoices import service as supplier_invoices
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import replica
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.si_fakes import insert_si, put
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def linked_payment(session: AsyncSession, company: UUID, user: User, si: str, amount: Any, entry: UUID) -> str:
  row = await put(
    session,
    "supplier_invoice_payments",
    {
      "user_id": user.id,
      "company_id": company,
      "supplier_invoice_id": si,
      "payment_date": date(2020, 6, 15),
      "amount": Decimal(amount),
      "currency": "SEK",
      "journal_entry_id": entry,
    },
  )
  return str(row["id"])


class TestUnlinkSupplierInvoiceFromVoucher:
  async def test_takes_the_payment_row_back_and_answers_what_the_invoice_owes(self, session: AsyncSession, company: UUID, user: User) -> None:
    si = await insert_si(session, company, user.id, status="paid", total=Decimal(1000), paid_amount=Decimal(1000), remaining_amount=Decimal(0))
    entry = await posted_entry(session, company, user)
    await linked_payment(session, company, user, si, 600, entry)
    payment = await linked_payment(session, company, user, si, 400, entry)

    outcome = await unlink_supplier_invoice_from_voucher(session, user.id, company, {"supplierInvoiceId": si, "paymentId": payment})

    assert outcome == {
      "ok": True,
      "result": {
        "paymentId": payment,
        "journalEntryId": str(entry),
        "unlinkedAmount": 400,
        "invoiceStatus": "partially_paid",
        "paidAmount": 600,
        "remainingAmount": 400,
        "documentOnVoucher": False,
      },
    }
    assert await fetch_row(session, "supplier_invoice_payments", payment) is None
    invoice = await fetch_row(session, "supplier_invoices", si)
    assert invoice is not None
    assert (invoice["status"], invoice["paid_amount"], invoice["remaining_amount"]) == ("partially_paid", 600, 400)
    voucher = await fetch_row(session, "journal_entries", entry)
    assert voucher is not None
    assert voucher["status"] == "posted"

  async def test_calls_the_rpc_with_the_company_the_user_the_invoice_and_the_payment_row(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[Any] = []

    async def rpc(_session: Any, *args: Any) -> dict[str, Any]:
      calls.append(args)
      return {
        "ok": True,
        "payment_id": "pay-1",
        "journal_entry_id": "je-1",
        "unlinked_amount": 400,
        "invoice_status": "partially_paid",
        "paid_amount": 600,
        "remaining_amount": 400,
        "document_on_voucher": True,
      }

    monkeypatch.setattr(supplier_invoices, "unlink_supplier_invoice_from_voucher", rpc)
    outcome = await unlink_supplier_invoice_from_voucher(session, user.id, company, {"supplierInvoiceId": "inv-1", "paymentId": "pay-1"})
    assert calls == [(company, user.id, "inv-1", "pay-1")]
    assert outcome["result"]["documentOnVoucher"] is True

  async def test_passes_a_refusal_through_with_its_code_and_details(self, session: AsyncSession, company: UUID, user: User) -> None:
    si = await insert_si(session, company, user.id, status="paid", currency="EUR", paid_amount=Decimal(12500), remaining_amount=Decimal(0))
    payment = await linked_payment(session, company, user, si, 400, await posted_entry(session, company, user))
    assert await unlink_supplier_invoice_from_voucher(session, user.id, company, {"supplierInvoiceId": si, "paymentId": payment}) == {
      "ok": False,
      "code": "UNLINK_SI_VOUCHER_FOREIGN_CURRENCY",
      "details": {"invoice_currency": "EUR", "payment_currency": "SEK"},
    }

  async def test_answers_a_database_error_and_an_empty_response_as_db_error(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ids = {"supplierInvoiceId": "inv-1", "paymentId": "pay-1"}
    # Ids Postgres cannot read: the real RPC raises, and the session survives.
    unreadable = await unlink_supplier_invoice_from_voucher(session, user.id, company, ids)
    assert (unreadable["ok"], unreadable["code"]) == (False, "UNLINK_SI_VOUCHER_DB_ERROR")

    answers: list[Any] = [DBAPIError("SELECT 1", {}, Exception("CASH_ACCOUNT_OPERATION_BUSY")), None]

    async def rpc(*_args: Any) -> Any:
      answer = answers.pop(0)
      if isinstance(answer, BaseException):
        raise answer
      return answer

    monkeypatch.setattr(supplier_invoices, "unlink_supplier_invoice_from_voucher", rpc)
    assert await unlink_supplier_invoice_from_voucher(session, user.id, company, ids) == {
      "ok": False,
      "code": "UNLINK_SI_VOUCHER_DB_ERROR",
      "details": {"reason": "CASH_ACCOUNT_OPERATION_BUSY"},
    }
    empty = await unlink_supplier_invoice_from_voucher(session, user.id, company, ids)
    assert (empty["ok"], empty["code"], empty["details"]) == (False, "UNLINK_SI_VOUCHER_DB_ERROR", {"reason": "empty RPC response"})


PAID = {"status": "paid", "currency": "SEK", "payment_journal_entry_id": None}


def row(id_: str, journal_entry_id: Any, **overrides: Any) -> dict[str, Any]:
  return {"id": id_, "journal_entry_id": journal_entry_id, "transaction_id": None, "notes": None, "currency": "SEK", "payment_exchange_rate": None, **overrides}


async def vouchers(session: AsyncSession, company: UUID, user: User, *source_types: str) -> dict[str, UUID]:
  period = await insert_period(session, company, user.id, start=date(2020, 1, 1), end=date(2020, 12, 31))
  lines = [("6200", 500, 0), ("1930", 0, 500)]
  # Trigger enforcement off: an `import` verifikat would need its SIE batch.
  async with replica(session):
    return {s: (await insert_entry(session, company, user.id, period, lines, entry_date=date(2020, 6, 15), source_type=s))[0] for s in source_types}


class TestUnlinkablePaymentIds:
  async def test_offers_a_plain_link_to_a_manual_or_imported_verifikat(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await vouchers(session, company, user, "manual", "import")
    payments = [row("a", je["manual"]), row("b", je["import"], notes="Betald via bank")]
    assert await unlinkable_payment_ids(session, company, PAID, payments) == ["a", "b"]

  async def test_leaves_out_what_the_rpc_refuses_on_the_row_alone(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Every row names the same manual verifikat, which would be offered on its own.
    manual = (await vouchers(session, company, user, "manual"))["manual"]
    own = uuid4()
    refused = [
      row("bank", manual, transaction_id="tx-1"),
      row("no-voucher", None),
      row("evidence", manual, notes="settlement-evidence: import"),
      row("fx-row", manual, currency="EUR"),
      row("fx-rate", manual, payment_exchange_rate=11.3),
      row("own-payment", own),
    ]
    assert await unlinkable_payment_ids(session, company, {**PAID, "payment_journal_entry_id": own}, refused) == []
    assert await unlinkable_payment_ids(session, company, {**PAID, "payment_journal_entry_id": manual}, [row("own-payment", manual)]) == []

  async def test_leaves_out_payment_verifikat_utlagg_and_kvittning_by_source_type(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await vouchers(session, company, user, "supplier_invoice_paid", "supplier_invoice_cash_payment", "expense_claim", "counterparty_setoff", "manual")
    payments = [
      row("paid", je["supplier_invoice_paid"]),
      row("cash", je["supplier_invoice_cash_payment"]),
      row("claim", je["expense_claim"]),
      row("setoff", je["counterparty_setoff"]),
      row("gone", uuid4()),
      row("link", je["manual"]),
    ]
    assert await unlinkable_payment_ids(session, company, PAID, payments) == ["link"]

  async def test_offers_nothing_on_an_invoice_that_is_not_paid_or_is_in_a_foreign_currency(self, session: AsyncSession, company: UUID, user: User) -> None:
    payments = [row("a", (await vouchers(session, company, user, "manual"))["manual"])]
    assert await unlinkable_payment_ids(session, company, {**PAID, "status": "credited"}, payments) == []
    assert await unlinkable_payment_ids(session, company, {**PAID, "currency": "EUR"}, payments) == []

  async def test_offers_nothing_when_the_verifikat_cannot_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    # An id Postgres cannot read fails the read, as the TS's queued error did.
    manual = (await vouchers(session, company, user, "manual"))["manual"]
    assert await unlinkable_payment_ids(session, company, PAID, [row("a", manual), row("b", "je-1")]) == []
