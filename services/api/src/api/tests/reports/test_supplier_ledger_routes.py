"""Ports of src/app/api/reports/supplier-ledger/{pdf,supplier/[supplierId]/invoices}/__tests__/route.test.ts and the leverantörsreskontra's rows of
src/app/api/reports/__tests__/ledger-as-of-doors.test.ts, over real supplier invoices."""

from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.dates import today_iso_stockholm
from api.reports import ledgers, reskontra_balance_date
from api.reports.supplier_ledger import generate_supplier_ledger
from api.tests.reports.conftest import Books, pdf_text
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

LEDGER = "/reports/supplier-ledger"
DOORS = [LEDGER, f"{LEDGER}/pdf", f"{LEDGER}/xlsx"]


@pytest.fixture
def ledger_reads(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=ledgers.generate_supplier_ledger)
  monkeypatch.setattr(ledgers, "generate_supplier_ledger", read)
  return read


class Suppliers:
  def __init__(self, books: Books) -> None:
    self.books = books
    self._arrival = 0

  async def supplier(self, name: str) -> str:
    return await self.books.insert("suppliers", name=name, supplier_type="swedish_business")

  async def invoice(self, supplier_id: str, total: Any, due_date: str = "2026-06-01", **columns: Any) -> str:
    self._arrival += 1
    return await self.books.insert(
      "supplier_invoices",
      **{
        "supplier_id": supplier_id,
        "supplier_invoice_number": f"L{self._arrival}",
        "arrival_number": self._arrival,
        "invoice_date": "2026-01-01",
        "due_date": due_date,
        "status": "approved",
        "currency": "SEK",
        "subtotal": total,
        "vat_amount": 0,
        "total": total,
        "paid_amount": 0,
        "remaining_amount": total,
        **columns,
      },
    )


@pytest_asyncio.fixture
async def purchases(books: Books) -> Suppliers:
  """Lagret AB: 500 not due and 100 a day late on 15 June. Import GmbH: 10 EUR at 11.475, and 7 USD without a rate."""
  made = Suppliers(books)
  lagret, importer = await made.supplier("Lagret AB"), await made.supplier("Import GmbH")
  await made.invoice(importer, 10, "2026-04-01", currency="EUR", exchange_rate="11.475")
  await made.invoice(importer, 7, currency="USD")
  await made.invoice(lagret, 500, "2026-06-30")
  await made.invoice(lagret, 100, "2026-06-14")
  return made


@pytest.mark.parametrize("url", DOORS)
class TestAsOfDate:
  async def test_answers_401_without_a_session(self, anonymous: httpx.AsyncClient, url: str) -> None:
    assert (await anonymous.get(url, params={"as_of_date": "2026-06-30"})).status_code == 401

  @pytest.mark.parametrize(("value", "message"), [("garbage", "ÅÅÅÅ-MM-DD"), ("2026-02-31", "kalendern"), ("1999-12-31", "mellan 2000")])
  async def test_refuses_a_date_it_cannot_use_the_ledger_never_read(
    self, client: httpx.AsyncClient, books: Books, ledger_reads: AsyncMock, url: str, value: str, message: str
  ) -> None:
    res = await client.get(url, params={"as_of_date": value})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert message in res.json()["error"]["message"]
    ledger_reads.assert_not_awaited()

  async def test_ages_against_a_real_date(self, client: httpx.AsyncClient, books: Books, ledger_reads: AsyncMock, ledger_leases: list[str], url: str) -> None:
    assert (await client.get(url, params={"as_of_date": "2026-06-30"})).status_code == 200
    assert ledger_reads.await_args is not None
    assert ledger_reads.await_args.args[1:] == (books.company_id, "2026-06-30")
    assert ledger_leases == ([] if url == LEDGER else ["report_export"])

  async def test_reads_no_date_as_today(self, client: httpx.AsyncClient, books: Books, ledger_reads: AsyncMock, url: str) -> None:
    assert (await client.get(url)).status_code == 200
    [call] = ledger_reads.await_args_list
    assert call.args[2] in (None, today_iso_stockholm())


@pytest.fixture
def during_2026(monkeypatch: pytest.MonkeyPatch) -> None:
  """The books' fiscal year still runs, so the reconciliation reads the live register."""
  monkeypatch.setattr(reskontra_balance_date, "today_iso_stockholm", lambda: "2026-06-15")


class TestSupplierLedger:
  async def test_ages_in_kronor_and_counts_what_it_cannot_convert(self, client: httpx.AsyncClient, purchases: Suppliers) -> None:
    ledger = (await client.get(LEDGER, params={"as_of_date": "2026-06-15"})).json()["data"]["ledger"]
    lagret, importer = ledger["entries"]
    assert (lagret["supplier_name"], lagret["current"], lagret["days_1_30"], lagret["total_outstanding"]) == ("Lagret AB", 500, 100, 600)
    assert (importer["supplier_name"], importer["days_61_90"], importer["total_outstanding"]) == ("Import GmbH", 114.75, 114.75)
    assert "invoices" not in lagret
    totals = {key: ledger[key] for key in ledger if key != "entries"}
    assert totals == {"total_outstanding": 714.75, "total_current": 500, "total_overdue": 214.75, "unpaid_count": 4, "unconverted_fx_count": 1}

  async def test_a_past_date_reopens_what_was_paid_after_it_and_skips_what_was_not(self, client: httpx.AsyncClient, books: Books) -> None:
    made = Suppliers(books)
    supplier = await made.supplier("Lagret AB")
    paid = {"status": "paid", "remaining_amount": 0}
    await made.invoice(supplier, 300, **paid, paid_amount=300, paid_at="2026-07-10T10:00:00+00:00")
    await made.invoice(supplier, 40, **paid, paid_amount=40, paid_at="2026-06-01T10:00:00+00:00")
    partly = await made.invoice(supplier, 100, status="partially_paid", paid_amount=60, remaining_amount=40)
    for day, amount in (("2026-06-01", 25), ("2026-07-01", 35)):
      await books.insert("supplier_invoice_payments", supplier_invoice_id=partly, payment_date=day, amount=amount, currency="SEK")
    ledger = (await client.get(LEDGER, params={"as_of_date": "2026-06-15"})).json()["data"]["ledger"]
    assert (ledger["total_outstanding"], ledger["unpaid_count"]) == (375, 2)
    assert (await client.get(LEDGER)).json()["data"]["ledger"]["total_outstanding"] == 40

  @pytest.mark.usefixtures("during_2026")
  async def test_reconciles_with_2440_its_opening_balance_included(self, client: httpx.AsyncClient, purchases: Suppliers) -> None:
    books = purchases.books
    last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
    await books.verifikat("2025-12-01", ("4010", 200, 0), ("2440", 0, 200), fiscal_period_id=last_year)
    await books.verifikat("2026-05-01", ("4010", "514.75", 0), ("2440", 0, "514.75"))
    data = (await client.get(LEDGER, params={"period_id": str(books.period_id)})).json()["data"]
    assert data["reconciliation"] == {
      "supplier_ledger_total": 714.75,
      "as_of_date": None,
      "account_2440_balance": 714.75,
      "difference": 0,
      # An invoice without a rate is in neither figure: the year cannot be stamped Avstämd.
      "is_reconciled": False,
      "unconverted_fx_count": 1,
    }

  async def test_lists_the_open_invoices_behind_an_entry_when_asked(self, purchases: Suppliers) -> None:
    report = await generate_supplier_ledger(purchases.books.session, purchases.books.company_id, "2026-06-15", include_invoices=True)
    [importer] = [e for e in report["entries"] if e["supplier_name"] == "Import GmbH"]
    [invoice] = importer["invoices"]
    assert (invoice["supplier_invoice_number"], invoice["currency"], invoice["outstanding"], invoice["days_overdue"]) == ("L1", "EUR", 10, 75)
    assert str(invoice["outstanding_sek"]) == "114.75"

  async def test_a_failed_read_is_an_empty_ledger_unless_strict(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("api.reports.supplier_ledger.fetch_supplier_ledger_invoices", AsyncMock(side_effect=RuntimeError("boom")))
    assert (await generate_supplier_ledger(books.session, books.company_id))["entries"] == []
    with pytest.raises(RuntimeError, match="boom"):
      await generate_supplier_ledger(books.session, books.company_id, strict=True)


class TestSupplierLedgerFiles:
  async def test_writes_the_aging_as_xlsx(self, client: httpx.AsyncClient, purchases: Suppliers) -> None:
    res = await client.get(f"{LEDGER}/xlsx", params={"as_of_date": "2026-06-15"})
    assert res.status_code == 200
    assert 'filename="leverantorsreskontra-testbolaget-ab-20260615.xlsx"' in res.headers["content-disposition"]
    workbook = load_workbook(BytesIO(res.content))
    assert [[c.value for c in row] for row in workbook["Leverantörsreskontra"].iter_rows()] == [
      ["Leverantör", "Ej förfallet", "1-30 dagar", "31-60 dagar", "61-90 dagar", "90+ dagar", "Totalt utestående"],
      ["Lagret AB", 500, 100, 0, 0, 0, 600],
      ["Import GmbH", 0, 0, 0, 114.75, 0, 114.75],
    ]

  async def test_answers_404_without_company_settings(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    res = await client.get(f"{LEDGER}/pdf", params={"as_of_date": "2026-06-30"})
    assert res.status_code == 404
    assert res.json() == {"error": "Företagsinställningar saknas"}

  async def test_renders_a_pdf_for_the_requested_date(self, client: httpx.AsyncClient, purchases: Suppliers) -> None:
    res = await client.get(f"{LEDGER}/pdf", params={"as_of_date": "2026-06-15"})
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert 'filename="leverantorsreskontra-testbolaget-ab-20260615.pdf"' in res.headers["content-disposition"]
    shown = pdf_text(res)
    for expected in ("Leverantörsreskontra", "Lagret AB", "714,75"):
      assert expected in shown, expected

  @pytest.mark.parametrize("door", ["pdf", "xlsx"])
  async def test_answers_500_when_the_ledger_fails(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch, door: str) -> None:
    monkeypatch.setattr(ledgers, "generate_supplier_ledger", AsyncMock(side_effect=RuntimeError("boom")))
    assert (await client.get(f"{LEDGER}/{door}", params={"as_of_date": "2026-06-30"})).status_code == 500


def drill(supplier_id: str) -> str:
  return f"{LEDGER}/supplier/{supplier_id}/invoices"


class TestSupplierInvoices:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(drill(str(uuid4())))).status_code == 401

  async def test_returns_404_when_the_supplier_is_unknown(self, client: httpx.AsyncClient, books: Books) -> None:
    for unknown in (str(uuid4()), "sup-1"):
      res = await client.get(drill(unknown))
      assert (res.status_code, res.json()) == (404, {"error": "Leverantör saknas"})

  async def test_returns_supplier_invoices_with_their_verifikat(self, client: httpx.AsyncClient, books: Books) -> None:
    made = Suppliers(books)
    supplier = await made.supplier("Office Supply AB")
    entry = await books.verifikat(
      "2026-05-10", ("6110", 2500, 0), ("2440", 0, 2500), description="Leverantörsfaktura INV-7", voucher_series="B", voucher_number=33
    )
    booked = await made.invoice(supplier, 2500, "2026-06-10", invoice_date="2026-05-10", supplier_invoice_number="INV-7", registration_journal_entry_id=entry)
    unbooked = await made.invoice(supplier, 100, invoice_date="2026-05-11", supplier_invoice_number="INV-8", paid_amount=20, remaining_amount=80)
    await made.invoice(await made.supplier("Annan AB"), 9)
    res = await client.get(drill(supplier))
    assert res.status_code == 200
    common = {"debit": 0, "currency": "SEK"}
    assert res.json()["data"] == {
      "supplier_id": supplier,
      "supplier_name": "Office Supply AB",
      "lines": [
        {
          **common,
          "journal_entry_id": entry,
          "voucher_number": 33,
          "voucher_series": "B",
          "date": "2026-05-10",
          "description": "Leverantörsfaktura INV-7",
          "credit": 2500,
          "supplier_invoice_id": booked,
          "supplier_invoice_number": "INV-7",
          "remaining": 2500,
          "remaining_sek": 2500,
          "paid_amount": 0,
          "due_date": "2026-06-10",
        },
        {
          **common,
          "journal_entry_id": "",
          "voucher_number": 0,
          "voucher_series": "A",
          "date": "2026-05-11",
          "description": "Leverantörsfaktura INV-8",
          "credit": 80,
          "supplier_invoice_id": unbooked,
          "supplier_invoice_number": "INV-8",
          "remaining": 80,
          "remaining_sek": 80,
          "paid_amount": 20,
          "due_date": "2026-06-01",
        },
      ],
      "unconverted_fx_count": 0,
      "next_cursor": None,
    }

  async def test_never_reports_a_foreign_amount_as_sek_when_the_exchange_rate_is_missing(self, client: httpx.AsyncClient, books: Books) -> None:
    made = Suppliers(books)
    supplier = await made.supplier("Euro Supply GmbH")
    await made.invoice(supplier, 1000, currency="EUR")
    data = (await client.get(drill(supplier))).json()["data"]
    [line] = data["lines"]
    assert (line["credit"], line["remaining"], line["currency"], line["remaining_sek"]) == (0, 1000, "EUR", None)
    assert data["unconverted_fx_count"] == 1

  async def test_lets_the_consumer_tell_an_unconverted_row_from_a_converted_one(self, client: httpx.AsyncClient, books: Books) -> None:
    """The TS's third row, an approved invoice with nothing remaining, is refused by the population here as there: only the RPC's
    JS stand-in listed it."""
    made = Suppliers(books)
    supplier = await made.supplier("Euro Supply GmbH")
    await made.invoice(supplier, 1000, currency="EUR", invoice_date="2026-05-10")
    await made.invoice(supplier, 100, currency="EUR", exchange_rate="11.5", invoice_date="2026-05-11")
    data = (await client.get(drill(supplier))).json()["data"]
    assert [(line["remaining_sek"], line["credit"]) for line in data["lines"]] == [(None, 0), (1150, 1150)]
    assert data["unconverted_fx_count"] == 1

  async def test_lists_every_open_invoice_in_invoice_date_order_and_counts_fx_rows_over_the_full_set(self, client: httpx.AsyncClient, books: Books) -> None:
    made = Suppliers(books)
    supplier = await made.supplier("Volym AB")
    first = await made.invoice(supplier, 100, invoice_date="2026-05-10")
    await books.session.execute(
      text("""
        INSERT INTO supplier_invoices (company_id, user_id, supplier_id, supplier_invoice_number, arrival_number, invoice_date, due_date, status,
          currency, subtotal, vat_amount, total, paid_amount, remaining_amount)
        SELECT company_id, user_id, supplier_id, 'V' || i, 1000 + i, invoice_date, due_date, status, currency, 100, 0, 100, 0, 100
        FROM supplier_invoices, generate_series(1, 1000) i WHERE id = CAST(:id AS uuid)
      """),
      {"id": first},
    )
    earliest = await made.invoice(supplier, 100, currency="EUR", invoice_date="2026-05-01")
    data = (await client.get(drill(supplier))).json()["data"]
    assert len(data["lines"]) == 1002
    assert data["lines"][0]["supplier_invoice_id"] == earliest
    ids = [line["supplier_invoice_id"] for line in data["lines"][1:]]
    assert ids == sorted(ids)
    assert (data["unconverted_fx_count"], data["next_cursor"]) == (1, None)
