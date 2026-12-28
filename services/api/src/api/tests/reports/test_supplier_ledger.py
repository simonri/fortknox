"""Port of src/lib/reports/__tests__/supplier-ledger.test.ts, over real supplier invoices where the TS had a JS twin of the RPC."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.reports import supplier_ledger
from api.reports.supplier_ledger import generate_supplier_ledger
from api.tests.reports.conftest import Books
from api.tests.reports.reskontra_rows import write_rows

pytestmark = pytest.mark.asyncio

type Row = dict[str, Any]

AS_OF = "2024-06-15"


def invoice(total: float, due_date: str = "2024-07-01", supplier: str = "Leverantör A", **columns: Any) -> Row:
  return {"supplier_id": supplier, "supplier_name": supplier, "invoice_date": "2024-01-01", "due_date": due_date, "total": total, **columns}


async def ledger(books: Books, invoices: list[Row], as_of: str | None = None, payments: list[Row] | None = None) -> dict[str, Any]:
  await write_rows(books, {"supplier_invoices": invoices, "supplier_invoice_payments": payments or []})
  return await generate_supplier_ledger(books.session, books.company_id, as_of)


class TestSupplierLedger:
  async def test_an_empty_report_when_there_are_no_invoices(self, books: Books) -> None:
    assert await ledger(books, []) == {
      "entries": [],
      "total_outstanding": 0,
      "total_current": 0,
      "total_overdue": 0,
      "unpaid_count": 0,
      "unconverted_fx_count": 0,
    }

  async def test_an_empty_report_when_the_read_fails(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supplier_ledger, "fetch_supplier_ledger_invoices", AsyncMock(side_effect=RuntimeError("DB error")))
    report = await ledger(books, [invoice(1000)])
    assert (report["entries"], report["total_outstanding"]) == ([], 0)

  async def test_places_invoices_in_the_right_aging_buckets(self, books: Books) -> None:
    due = {"2024-06-20": 5000, "2024-06-01": 3000, "2024-05-01": 2000, "2024-04-01": 1500, "2024-02-01": 1000}
    [entry] = (await ledger(books, [invoice(total, day) for day, total in due.items()], AS_OF))["entries"]
    buckets = ("current", "days_1_30", "days_31_60", "days_61_90", "days_90_plus", "total_outstanding")
    assert [entry[bucket] for bucket in buckets] == [5000, 3000, 2000, 1500, 1000, 12500]

  async def test_groups_by_supplier_and_names_a_missing_one(self, books: Books) -> None:
    report = await ledger(books, [invoice(5000), invoice(3000, supplier_id="sup-2", supplier_name=None)], AS_OF)
    assert [entry["supplier_name"] for entry in report["entries"]] == ["Leverantör A", "Okänd leverantör"]

  async def test_lists_the_suppliers_by_what_is_owed(self, books: Books) -> None:
    report = await ledger(books, [invoice(1000, supplier="Small"), invoice(10000, supplier="Large"), invoice(5000, supplier="Medium")], AS_OF)
    assert [entry["supplier_name"] for entry in report["entries"]] == ["Large", "Medium", "Small"]

  async def test_sums_the_grand_totals(self, books: Books) -> None:
    report = await ledger(books, [invoice(5000, supplier="A"), invoice(3000, "2024-06-01", "B")], AS_OF)
    assert (report["total_outstanding"], report["total_current"], report["total_overdue"], report["unpaid_count"]) == (8000, 5000, 3000, 2)

  async def test_converts_foreign_invoices_at_their_rate(self, books: Books) -> None:
    """EUR and USD invoices were once summed as kronor, and the ledger drifted from 2440."""
    invoices = [
      invoice(225, "2024-06-01", "Anthropic", currency="EUR", exchange_rate=11),
      invoice(6.25, "2024-06-01", "Anthropic", currency="USD", exchange_rate=10),
      invoice(1000, "2024-06-01", "Svensk leverantör"),
    ]
    report = await ledger(books, invoices, AS_OF)
    assert [(e["supplier_name"], float(e["days_1_30"]), float(e["total_outstanding"])) for e in report["entries"]] == [
      ("Anthropic", 2537.5, 2537.5),
      ("Svensk leverantör", 1000, 1000),
    ]
    assert report["total_outstanding"] == 3537.5

  async def test_counts_a_foreign_invoice_without_a_rate_outside_the_totals(self, books: Books) -> None:
    invoices = [invoice(100, "2024-06-01", "Legacy", currency="EUR"), invoice(500, "2024-06-01", "SEK supplier")]
    report = await ledger(books, invoices, AS_OF)
    assert (report["total_outstanding"], report["unconverted_fx_count"]) == (500, 1)
    assert [entry["supplier_name"] for entry in report["entries"]] == ["SEK supplier"]

  async def test_rounds_to_ore(self, books: Books) -> None:
    invoices = [invoice(33.33), invoice(33.33, "2024-07-02"), invoice(33.34, "2024-07-03")]
    report = await ledger(books, invoices, AS_OF)
    assert (report["total_outstanding"], report["total_current"]) == (100, 100)


class TestAsOfADate:
  """#1021: the ledger as it stood on the day."""

  @staticmethod
  def paid(total: int, paid_at: str, **columns: Any) -> Row:
    return invoice(total, "2024-06-01", invoice_date="2024-05-01", status="paid", paid_amount=total, paid_at=f"{paid_at}T10:00:00Z", **columns)

  async def test_reopens_an_invoice_paid_after_the_date(self, books: Books) -> None:
    payments = [{"supplier_invoice_id": "si-1", "amount": 8000, "payment_date": "2024-07-01"}]
    report = await ledger(books, [self.paid(8000, "2024-07-01", id="si-1")], AS_OF, payments)
    assert [entry["total_outstanding"] for entry in report["entries"]] == [8000]
    assert (report["total_outstanding"], report["unpaid_count"]) == (8000, 1)

  async def test_counts_the_payments_up_to_the_date_and_skips_what_was_settled(self, books: Books) -> None:
    payments = [
      {"supplier_invoice_id": "si-1", "amount": 4000, "payment_date": "2024-06-10"},
      {"supplier_invoice_id": "si-1", "amount": 6000, "payment_date": "2024-07-05"},
    ]
    report = await ledger(books, [self.paid(10000, "2024-07-05", id="si-1"), self.paid(500, "2024-06-01")], AS_OF, payments)
    assert (len(report["entries"]), report["total_outstanding"], report["unpaid_count"]) == (1, 6000, 1)

  async def test_falls_back_to_paid_at_without_payment_rows(self, books: Books) -> None:
    report = await ledger(books, [self.paid(3000, "2024-08-01")], AS_OF)
    assert (len(report["entries"]), report["total_outstanding"]) == (1, 3000)

  async def test_the_live_view_keeps_the_stored_remaining_amount(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    read = AsyncMock(wraps=supplier_ledger.fetch_supplier_ledger_invoices)
    monkeypatch.setattr(supplier_ledger, "fetch_supplier_ledger_invoices", read)
    report = await ledger(books, [invoice(3000, paid_amount=1000, remaining_amount=2000, status="partially_paid")])
    read.assert_awaited_once_with(books.session, books.company_id, as_of_date=None)
    assert (report["total_outstanding"], report["unpaid_count"]) == (2000, 1)
