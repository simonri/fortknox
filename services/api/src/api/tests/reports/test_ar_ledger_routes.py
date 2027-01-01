"""Ports of src/app/api/reports/ar-ledger/pdf/__tests__/route.test.ts, .../customer/[customerId]/invoices/__tests__/route.test.ts
and the kundreskontra's rows of src/app/api/reports/__tests__/ledger-as-of-doors.test.ts (the supplier ledger's rows come with
reports.api.01's second part), over real invoices where the TS had a JS twin of the RPC."""

from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from api.common.dates import today_iso_stockholm
from api.reports import ar_ledger_endpoints, ledgers, reskontra_balance_date
from api.reports.ar_ledger import AR_LEDGER_STATUSES
from api.tests.reports.conftest import Books, pdf_text
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

LEDGER = "/reports/ar-ledger"
DOORS = [LEDGER, f"{LEDGER}/pdf", f"{LEDGER}/xlsx"]


@pytest.fixture
def ledger_reads(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=ledgers.generate_ar_ledger)
  monkeypatch.setattr(ledgers, "generate_ar_ledger", read)
  return read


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


class TestArLedger:
  @pytest.mark.usefixtures("during_2026")
  async def test_ages_in_kronor_and_reconciles_with_1510_and_1513(self, client: httpx.AsyncClient, books: Books) -> None:
    acme = await books.customer()
    await books.invoice(acme, "F001", 1000)
    await books.invoice(acme, "F002", 100, currency="EUR", exchange_rate="11.475", due_date="2026-12-31")
    await books.verifikat(
      "2025-12-31",
      ("1510", 500, 0),
      ("3001", 0, 500),
      fiscal_period_id=await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31"),
    )
    await books.verifikat("2026-05-01", ("1510", "1647.5", 0), ("3001", 0, "1647.5"))
    res = await client.get(LEDGER, params={"as_of_date": "2026-06-15", "period_id": str(books.period_id)})
    assert res.status_code == 200
    data = res.json()["data"]
    [entry] = data["ledger"]["entries"]
    assert (entry["current"], entry["days_1_30"], entry["total_outstanding"]) == (1147.5, 1000, 2147.5)
    assert [i["days_overdue"] for i in entry["invoices"]] == [14, 0]
    assert data["ledger"]["total_overdue"] == 1000
    # The derived ingående balans of 500 is in the account's UB.
    assert data["reconciliation"] == {
      "ar_ledger_total": 2147.5,
      "as_of_date": None,
      "account_1510_balance": 2147.5,
      "difference": 0,
      "is_reconciled": True,
      "unconverted_fx_count": 0,
      "pre_register_ar_in_period": False,
    }

  async def test_each_bucket_ends_on_its_last_day_and_a_settled_invoice_is_left_out(self, client: httpx.AsyncClient, books: Books) -> None:
    acme = await books.customer()
    for number, due_date in enumerate(("2026-06-30", "2026-05-31", "2026-05-30", "2026-05-01", "2026-04-30", "2026-04-01", "2026-03-31")):
      await books.invoice(acme, f"F{number}", 10**number, invoice_date="2026-01-01", due_date=due_date)
    await books.invoice(acme, "F9", 0, invoice_date="2026-01-01", due_date="2026-04-01", status="paid", paid_at="2026-02-01")
    [entry] = (await client.get(LEDGER, params={"as_of_date": "2026-06-30"})).json()["data"]["ledger"]["entries"]
    assert [entry[b] for b in ("current", "days_1_30", "days_31_60", "days_61_90", "days_90_plus")] == [1, 10, 1100, 110_000, 1_000_000]
    assert len(entry["invoices"]) == 7

  async def test_an_invoice_credited_after_the_date_was_still_open_on_it(self, client: httpx.AsyncClient, books: Books) -> None:
    acme = await books.customer()
    original = await books.invoice(acme, "F001", 1000, invoice_date="2026-01-10", status="credited")
    await books.invoice(acme, "K001", -1000, invoice_date="2026-05-02", credited_invoice_id=original)
    for as_of, owed in (("2026-05-01", [1000]), ("2026-05-02", [])):
      entries = (await client.get(LEDGER, params={"as_of_date": as_of})).json()["data"]["ledger"]["entries"]
      assert [e["total_outstanding"] for e in entries] == owed

  async def test_answers_no_reconciliation_without_a_period(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(LEDGER)).json()["data"]["reconciliation"] is None


class TestArLedgerXlsx:
  async def test_writes_the_aging_and_the_invoices_with_their_currency(self, client: httpx.AsyncClient, books: Books) -> None:
    acme = await books.customer("=Acme AB")
    await books.invoice(acme, "F001", 1000)
    await books.invoice(acme, "F003", 500, currency="USD")
    res = await client.get(f"{LEDGER}/xlsx", params={"as_of_date": "2026-06-15"})
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert 'filename="kundreskontra-testbolaget-ab-20260615.xlsx"' in res.headers["content-disposition"]
    workbook = load_workbook(BytesIO(res.content))
    assert workbook.sheetnames == ["Åldersfördelning", "Fakturor"]
    assert [[c.value for c in row] for row in workbook["Åldersfördelning"].iter_rows()] == [
      ["Kund", "Ej förfallet", "1-30 dagar", "31-60 dagar", "61-90 dagar", "90+ dagar", "Totalt utestående"],
      ["=Acme AB", 0, 1000, 0, 0, 0, 1000],
    ]
    sheet = workbook["Fakturor"]
    rows = {row[1].value: row for row in sheet.iter_rows(min_row=2)}
    assert [c.value for c in rows["F003"][4:]] == [500, 0, 500, None, 14, "USD"]
    assert rows["F001"][2].value.date().isoformat() == "2026-05-01"
    assert [c.number_format for c in rows["F001"][2:9]] == ["yyyy-mm-dd"] * 2 + ["#,##0.00"] * 3 + ['#,##0.00 " kr"', "#,##0"]
    assert sheet.freeze_panes == "A2"
    assert workbook["Åldersfördelning"]["A2"].data_type == "s"


class TestArLedgerPdf:
  @pytest_asyncio.fixture
  async def foreign_invoices(self, books: Books) -> None:
    """1 000 SEK, 1 000 EUR at 11.475 and 500 USD without a rate, missing from the aging totals."""
    acme = await books.customer()
    await books.invoice(acme, "F001", 1000)
    await books.invoice(acme, "F002", 1000, currency="EUR", exchange_rate="11.475")
    await books.invoice(acme, "F003", 500, currency="USD")

  async def test_answers_404_without_company_settings(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    res = await client.get(f"{LEDGER}/pdf", params={"as_of_date": "2026-06-30"})
    assert res.status_code == 404
    assert res.json() == {"error": "Företagsinställningar saknas"}

  async def test_renders_a_pdf_for_the_requested_date(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(f"{LEDGER}/pdf", params={"as_of_date": "2026-06-30"})
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert 'filename="kundreskontra-testbolaget-ab-20260630.pdf"' in res.headers["content-disposition"]
    assert "Inga utestående fakturor per detta datum." in pdf_text(res)

  async def test_answers_500_when_the_ledger_fails(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledgers, "generate_ar_ledger", AsyncMock(side_effect=RuntimeError("boom")))
    assert (await client.get(f"{LEDGER}/pdf", params={"as_of_date": "2026-06-30"})).status_code == 500

  async def test_bridges_the_invoice_currency_to_kronor(self, client: httpx.AsyncClient, books: Books, foreign_invoices: None) -> None:
    res = await client.get(f"{LEDGER}/pdf", params={"as_of_date": "2026-06-15"})
    assert res.status_code == 200
    shown = pdf_text(res)
    for expected in ("UTEST. SEK", "11 475,00", "12 475,00", "Åldersfördelning per kund (SEK)", "Fakturor (fakturans valuta)"):
      assert expected in shown, expected

  async def test_marks_a_foreign_invoice_without_a_rate_instead_of_dropping_it(self, client: httpx.AsyncClient, books: Books, foreign_invoices: None) -> None:
    shown = pdf_text(await client.get(f"{LEDGER}/pdf", params={"as_of_date": "2026-06-15"}))
    for expected in ("F003", "saknas", "1 faktura i utländsk valuta saknar växelkurs"):
      assert expected in shown, expected

  async def test_leaves_a_kronor_only_pdf_without_the_bridge_column(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.invoice(await books.customer(), "F001", 1000)
    shown = pdf_text(await client.get(f"{LEDGER}/pdf", params={"as_of_date": "2026-06-15"}))
    assert "UTEST. SEK" not in shown
    assert "Fakturor (SEK)" in shown


class TestCustomerInvoices:
  async def lines(self, client: httpx.AsyncClient, customer_id: str) -> list[dict[str, Any]]:
    res = await client.get(f"{LEDGER}/customer/{customer_id}/invoices")
    assert res.status_code == 200, res.text
    return res.json()["data"]["lines"]

  async def test_answers_401_without_a_session(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(f"{LEDGER}/customer/cust-1/invoices")).status_code == 401

  async def test_answers_404_for_an_unknown_customer(self, client: httpx.AsyncClient, books: Books) -> None:
    for customer_id in ("cust-1", str(books.company_id)):
      res = await client.get(f"{LEDGER}/customer/{customer_id}/invoices")
      assert (res.status_code, res.json()) == (404, {"error": "Kund saknas"})

  async def test_returns_the_invoices_with_their_verifikat(self, client: httpx.AsyncClient, books: Books) -> None:
    acme = await books.customer()
    invoice = await books.invoice(acme, "2026-001", 1250)
    await books.invoice(await books.customer("Annan AB"), "2026-002", 1)
    entry = await books.verifikat(
      "2026-05-01", ("1510", 1250, 0), ("3001", 0, 1250), source_type="invoice_created", source_id=invoice, voucher_number=22, description="Faktura 2026-001"
    )
    res = await client.get(f"{LEDGER}/customer/{acme}/invoices")
    assert res.json() == {
      "data": {
        "customer_id": acme,
        "customer_name": "Acme AB",
        "lines": [
          {
            "journal_entry_id": entry,
            "voucher_number": 22,
            "voucher_series": "A",
            "date": "2026-05-01",
            "description": "Faktura 2026-001",
            "debit": 1250,
            "credit": 0,
            "invoice_id": invoice,
            "invoice_number": "2026-001",
            "outstanding": 1250,
            "outstanding_sek": 1250,
            "currency": "SEK",
            "paid_amount": 0,
            "due_date": "2026-06-01",
          }
        ],
        "next_cursor": None,
      }
    }

  async def test_includes_a_partially_paid_invoice_with_its_remainder(self, client: httpx.AsyncClient, books: Books) -> None:
    assert "partially_paid" in AR_LEDGER_STATUSES
    acme = await books.customer()
    await books.invoice(acme, "2026024", 15625, paid_amount=15000, status="partially_paid")
    [line] = await self.lines(client, acme)
    assert (line["paid_amount"], line["outstanding"], line["outstanding_sek"], line["debit"]) == (15000, 625, 625, 625)

  async def test_shows_the_imported_verifikat_an_invoice_is_linked_to(self, client: httpx.AsyncClient, books: Books) -> None:
    acme = await books.customer()
    entry = await books.verifikat(
      "2026-03-02", ("1510", 12500, 0), ("3001", 0, 12500), source_type="import", voucher_series="B", voucher_number=45, description="Kundfaktura 1023"
    )
    await books.invoice(acme, "1023", 12500, journal_entry_id=entry)
    [line] = await self.lines(client, acme)
    assert (line["journal_entry_id"], line["voucher_series"], line["voucher_number"]) == (entry, "B", 45)
    assert (line["description"], line["outstanding"]) == ("Kundfaktura 1023", 12500)

  async def test_leaves_out_a_migrated_credit_note_whose_original_was_imported_as_paid(self, client: httpx.AsyncClient, books: Books) -> None:
    acme = await books.customer()
    await books.invoice(acme, "10", 1000)
    await books.invoice(acme, "6", -11615, status="credited")
    assert [line["invoice_number"] for line in await self.lines(client, acme)] == ["10"]

  async def test_shows_a_credit_note_whose_credit_paid_another_invoice_as_used(self, client: httpx.AsyncClient, books: Books) -> None:
    acme = await books.customer()
    entry = await books.verifikat("2026-09-10", ("3001", 40000, 0), ("1510", 0, 40000))
    await books.invoice(acme, "KR-F-1", -40000, invoice_date="2026-09-10", due_date="2026-09-10", journal_entry_id=entry)
    new = await books.invoice(acme, "F-2", 50000, invoice_date="2026-09-20", due_date="2026-10-20", paid_amount=40000, status="partially_paid")
    await books.insert("invoice_payments", invoice_id=new, journal_entry_id=entry, amount=40000, currency="SEK", payment_date="2026-09-10")
    lines = {line["invoice_number"]: (line["outstanding"], line["debit"], line["paid_amount"]) for line in await self.lines(client, acme)}
    assert lines == {"KR-F-1": (0, 0, -40000), "F-2": (10000, 10000, 40000)}

  async def test_answers_500_when_the_invoices_cannot_be_read(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    acme = await books.customer()
    monkeypatch.setattr(ar_ledger_endpoints.ar_ledger_invoices, "fetch_ar_ledger_invoices", AsyncMock(side_effect=RuntimeError("boom")))
    assert (await client.get(f"{LEDGER}/customer/{acme}/invoices")).status_code == 500

  @pytest.mark.parametrize(
    ("decision", "expected"),
    [
      (None, {"F-RUT": (3000, 7000), "F-PLAIN": (1250, 0)}),
      (("partially_paid", 2000), {"F-RUT": (1000, 9000), "F-PLAIN": (1250, 0)}),
      (("paid", 3000), {"F-PLAIN": (1250, 0)}),
    ],
    ids=["begäran not settled", "partly paid", "settled in full"],
  )
  async def test_a_rot_rut_invoice_awaiting_skatteverket(
    self, client: httpx.AsyncClient, books: Books, decision: tuple[str, int] | None, expected: dict[str, tuple[int, int]]
  ) -> None:
    """10 000 invoiced with 3 000 on 1513; the buyer's 7 000 is paid."""
    household = await books.customer("Hushållet")
    rut = await books.invoice(household, "F-RUT", 10000, paid_amount=7000, status="paid", deduction_total=3000)
    await books.invoice(household, "F-PLAIN", 1250)
    if decision:
      payout = await books.verifikat("2026-07-01", ("1930", decision[1], 0), ("1513", 0, decision[1]))
      request = await books.insert(
        "rot_rut_payout_requests",
        status=decision[0],
        settlement_journal_entry_id=payout,
        deduction_type="rut",
        name="Begäran",
        requested_total=3000,
        file_name="begaran.xml",
      )
      await books.insert("rot_rut_payout_request_items", request_id=request, invoice_id=rut, decided_amount=decision[1], requested_amount=3000)
    lines = await self.lines(client, household)
    assert {line["invoice_number"]: (line["outstanding"], line["paid_amount"]) for line in lines} == expected

  @pytest.mark.parametrize(("credit", "expected"), [(1000, {"F-2": 500}), (400, {"F-1": 600, "F-2": 500})], ids=["full credit", "partial credit"])
  async def test_sets_a_credit_note_against_the_invoice_it_credits(
    self, client: httpx.AsyncClient, books: Books, credit: int, expected: dict[str, int]
  ) -> None:
    acme = await books.customer()
    original = await books.invoice(acme, "F-1", 1000, status="credited")
    await books.invoice(acme, "KR-1", -credit, invoice_date="2026-10-20", due_date="2026-10-20", credited_invoice_id=original)
    await books.invoice(acme, "F-2", 500)
    assert {line["invoice_number"]: line["outstanding"] for line in await self.lines(client, acme)} == expected
