"""Port of src/lib/reports/__tests__/reskontra-population-reads.test.ts, over real invoices where the TS mocked the RPCs."""

from typing import Any

import pytest
from api.common.db_error import DatabaseError
from api.reports import ar_ledger_invoices, supplier_ledger_invoices
from api.reports.ar_ledger_invoices import fetch_ar_ledger_invoices
from api.reports.supplier_ledger_invoices import fetch_supplier_ledger_invoices
from api.tests.reconciliation.rows import raise_db_error
from api.tests.reports.conftest import Books
from api.tests.reports.reskontra_rows import ref, write_rows
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

AS_OF = "2026-06-30"


def failing(books: Books, message: str, code: str) -> Any:
  async def fail(*_args: Any) -> None:
    await raise_db_error(books.session, message, code)

  return fail


def ids(rows: list[dict[str, Any]]) -> set[str]:
  return {row["id"] for row in rows}


class TestFetchArLedgerInvoices:
  async def test_reads_the_live_population_or_one_customer_as_of_a_date(self, books: Books) -> None:
    open_invoice = {"total": 100, "paid_amount": 0, "status": "sent", "due_date": "2026-08-01"}
    invoices = [
      {**open_invoice, "id": "inv-1", "customer_id": "cust-1", "customer_name": "Ett AB"},
      {**open_invoice, "id": "inv-later", "customer_id": "cust-1", "customer_name": "Ett AB", "invoice_date": "2026-07-01"},
      {**open_invoice, "id": "inv-other", "customer_id": "cust-2", "customer_name": "Två AB"},
    ]
    await write_rows(books, {"invoices": invoices})
    live = await fetch_ar_ledger_invoices(books.session, books.company_id)
    assert ids(live) == {ref("inv-1"), ref("inv-later"), ref("inv-other")}
    of_customer = await fetch_ar_ledger_invoices(books.session, books.company_id, as_of_date=AS_OF, customer_id=ref("cust-1"))
    assert ids(of_customer) == {ref("inv-1")}

  async def test_raises_a_failed_read_with_its_sqlstate_so_a_timeout_stays_retryable(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    timeout = failing(books, "canceling statement due to statement timeout", "57014")
    monkeypatch.setattr(ar_ledger_invoices, "get_ar_ledger_invoices", timeout)
    with pytest.raises(DatabaseError, match="statement timeout") as raised:
      await fetch_ar_ledger_invoices(books.session, books.company_id)
    assert raised.value.code == "57014"
    assert (await books.session.execute(text("SELECT 1"))).scalar_one() == 1

  async def test_reads_an_empty_answer_as_no_invoices(self, books: Books) -> None:
    assert await fetch_ar_ledger_invoices(books.session, books.company_id) == []


class TestFetchSupplierLedgerInvoices:
  async def test_reads_the_live_population_or_one_supplier_as_of_a_date(self, books: Books) -> None:
    invoices = [
      {"id": "si-1", "supplier_id": "sup-1", "supplier_name": "Ett AB", "total": 100},
      {"id": "si-later", "supplier_id": "sup-1", "supplier_name": "Ett AB", "total": 100, "invoice_date": "2026-07-01"},
      {"id": "si-other", "supplier_id": "sup-2", "supplier_name": "Två AB", "total": 100},
    ]
    await write_rows(books, {"supplier_invoices": invoices})
    live = await fetch_supplier_ledger_invoices(books.session, books.company_id)
    assert ids(live) == {ref("si-1"), ref("si-later"), ref("si-other")}
    of_supplier = await fetch_supplier_ledger_invoices(books.session, books.company_id, as_of_date=AS_OF, supplier_id=ref("sup-1"))
    assert ids(of_supplier) == {ref("si-1")}

  async def test_raises_a_failed_read_with_its_sqlstate(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supplier_ledger_invoices, "get_supplier_ledger_invoices", failing(books, "permission denied", "42501"))
    with pytest.raises(DatabaseError) as raised:
      await fetch_supplier_ledger_invoices(books.session, books.company_id)
    assert raised.value.code == "42501"
