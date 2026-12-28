"""Port of src/lib/reports/__tests__/ar-ledger.test.ts, over real invoices where the TS had a JS twin of the RPC."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.reports import ar_ledger, credited_pairs
from api.reports.ar_ledger import generate_ar_ledger
from api.tests.reports.conftest import Books
from api.tests.reports.reskontra_rows import payout, ref, write_rows
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

type Row = dict[str, Any]


def invoice(number: str, total: float, **columns: Any) -> Row:
  return {
    "id": number,
    "customer_id": "cust-a",
    "customer_name": "Acme AB",
    "invoice_number": number,
    "invoice_date": "2024-05-01",
    "due_date": "2024-06-01",
    "total": total,
    "paid_amount": 0,
    "status": "sent",
    **columns,
  }


async def ledger(books: Books, invoices: list[Row], as_of: str | None = None, **tables: list[Row]) -> dict[str, Any]:
  await write_rows(books, {"invoices": invoices, **tables})
  return await generate_ar_ledger(books.session, books.company_id, as_of)


def rows_of(report: dict[str, Any]) -> dict[str, Row]:
  """Every listed invoice by its number."""
  return {row["invoice_number"]: row for entry in report["entries"] for row in entry["invoices"]}


def open_amounts(report: dict[str, Any]) -> dict[str, Any]:
  return {number: row["outstanding"] for number, row in rows_of(report).items()}


def pin_today(monkeypatch: pytest.MonkeyPatch, day: str) -> None:
  monkeypatch.setattr(ar_ledger, "today_iso_stockholm", lambda: day)


class TestArLedger:
  async def test_only_reads_fakturor(self, books: Books) -> None:
    report = await ledger(books, [invoice("F001", 1000), invoice("P001", 1000, document_type="proforma"), invoice("D001", 1000, document_type="delivery_note")])
    assert open_amounts(report) == {"F001": 1000}
    assert report["total_outstanding"] == 1000

  async def test_an_empty_report_when_there_are_no_invoices(self, books: Books) -> None:
    report = await ledger(books, [])
    assert (report["entries"], report["total_outstanding"], report["unpaid_count"]) == ([], 0, 0)

  async def test_an_empty_report_when_the_read_fails(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ar_ledger, "fetch_ar_ledger_invoices", AsyncMock(side_effect=RuntimeError("DB error")))
    report = await ledger(books, [invoice("F001", 1000)])
    assert (report["entries"], report["total_outstanding"]) == ([], 0)
    with pytest.raises(RuntimeError, match="DB error"):
      await generate_ar_ledger(books.session, books.company_id, strict=True)

  async def test_groups_invoices_by_customer_with_the_right_aging_buckets(self, books: Books) -> None:
    beta = {"customer_id": "cust-b", "customer_name": "Beta Corp"}
    report = await ledger(
      books,
      [
        invoice("F001", 5000, due_date="2024-06-20"),
        invoice("F002", 3000, paid_amount=1000, status="overdue"),
        invoice("F003", 10000, invoice_date="2024-01-01", due_date="2024-02-01", status="overdue", **beta),
      ],
      "2024-06-15",
    )
    # The largest total first.
    first, second = report["entries"]
    assert (first["customer_name"], first["total_outstanding"], first["days_90_plus"]) == ("Beta Corp", 10000, 10000)
    assert (second["customer_name"], second["total_outstanding"], second["current"], second["days_1_30"]) == ("Acme AB", 7000, 5000, 2000)
    assert len(second["invoices"]) == 2
    assert [report[key] for key in ("unpaid_count", "total_outstanding", "total_current", "total_overdue")] == [3, 17000, 5000, 12000]

  async def test_lists_the_customers_by_what_they_owe(self, books: Books) -> None:
    owed = {"a": 200, "b": 400, "c": 100, "d": 300}
    report = await ledger(books, [invoice(f"F-{name}", total, customer_id=name, customer_name=name) for name, total in owed.items()], "2024-06-15")
    assert [entry["customer_name"] for entry in report["entries"]] == ["b", "d", "a", "c"]

  async def test_outstanding_is_total_minus_paid_amount(self, books: Books) -> None:
    report = await ledger(books, [invoice("F001", 10000, paid_amount=7500)], "2024-06-15")
    assert open_amounts(report) == {"F001": 2500}
    assert report["total_outstanding"] == 2500

  async def test_sorts_a_customers_invoices_by_due_date(self, books: Books) -> None:
    report = await ledger(books, [invoice("F002", 1000, due_date="2024-07-01"), invoice("F001", 2000)], "2024-05-15")
    assert list(rows_of(report)) == ["F001", "F002"]

  async def test_ages_foreign_invoices_in_kronor_and_lists_them_in_their_currency(self, books: Books) -> None:
    report = await ledger(books, [invoice("F100", 225, currency="EUR", exchange_rate=11), invoice("F101", 1000)], "2024-06-15")
    [entry] = report["entries"]
    assert (entry["days_1_30"], entry["total_outstanding"]) == (3475, 3475)
    rows = rows_of(report)
    assert [rows["F100"][key] for key in ("outstanding", "currency", "outstanding_sek")] == [225, "EUR", 2475]
    assert rows["F101"]["outstanding_sek"] == 1000
    assert (report["total_outstanding"], report["unconverted_fx_count"]) == (3475, 0)

  async def test_lists_a_foreign_invoice_without_a_rate_outside_the_totals(self, books: Books) -> None:
    report = await ledger(books, [invoice("F200", 100, currency="EUR"), invoice("F201", 500)], "2024-06-15")
    assert (report["unconverted_fx_count"], report["total_outstanding"], report["entries"][0]["total_outstanding"]) == (1, 500, 500)
    rows = rows_of(report)
    assert len(rows) == 2
    assert (rows["F200"]["outstanding"], rows["F200"]["outstanding_sek"]) == (100, None)

  async def test_rounds_to_ore(self, books: Books) -> None:
    report = await ledger(books, [invoice("F001", 100.1, paid_amount=33.33)], "2024-06-15")
    assert [str(open_amounts(report)["F001"]), str(report["total_outstanding"])] == ["66.77", "66.77"]

  async def test_nets_a_credited_invoice_with_its_credit_note(self, books: Books) -> None:
    pair = [
      invoice("2026001", 1241.25, invoice_date="2026-05-05", due_date="2026-06-05", status="credited"),
      invoice("KR-2026001", -1241.25, invoice_date="2026-05-05", due_date="2026-05-05", credited_invoice_id="2026001"),
    ]
    report = await ledger(books, pair, "2026-05-05")
    assert report["entries"] == []
    assert [report[key] for key in ("total_outstanding", "total_current", "total_overdue", "unpaid_count")] == [0, 0, 0, 0]

  async def test_keeps_a_customer_whose_open_invoices_all_lack_a_rate(self, books: Books) -> None:
    """Its 0 kr means unknown, not settled: the rows unconverted_fx_count promises have to be reachable."""
    report = await ledger(books, [invoice("F300", 800, currency="EUR")], "2024-06-15")
    [entry] = report["entries"]
    assert (entry["customer_name"], entry["total_outstanding"]) == ("Acme AB", 0)
    [row] = entry["invoices"]
    assert (row["outstanding"], row["currency"], row["outstanding_sek"]) == (800, "EUR", None)
    assert [report[key] for key in ("unconverted_fx_count", "total_outstanding", "unpaid_count")] == [1, 0, 1]

  async def test_tells_nets_to_zero_from_all_without_a_rate_in_one_report(self, books: Books) -> None:
    dates = {"invoice_date": "2026-05-05", "due_date": "2026-06-05"}
    report = await ledger(
      books,
      [
        invoice("2026001", 2000, status="credited", **dates),
        invoice("KR-2026001", -2000, credited_invoice_id="2026001", **{**dates, "due_date": "2026-05-05"}),
        invoice("F400", 1500, currency="USD", customer_id="cust-fx", customer_name="Foreign Only AB", **dates),
      ],
      "2026-05-05",
    )
    assert [entry["customer_name"] for entry in report["entries"]] == ["Foreign Only AB"]
    assert (report["unconverted_fx_count"], report["total_outstanding"]) == (1, 0)

  async def test_a_credit_note_for_a_paid_invoice_is_owed_back(self, books: Books) -> None:
    report = await ledger(
      books,
      [
        invoice("2026001", 1000, paid_amount=1000, invoice_date="2026-04-01", due_date="2026-05-01", status="credited"),
        invoice("KR-2026001", -1000, invoice_date="2026-05-05", due_date="2026-05-05", credited_invoice_id="2026001"),
      ],
      "2026-05-05",
    )
    [entry] = report["entries"]
    assert (entry["total_outstanding"], report["total_outstanding"], report["unpaid_count"]) == (-1000, -1000, 1)

  async def test_names_a_missing_customer(self, books: Books) -> None:
    report = await ledger(books, [invoice("F001", 1000, customer_name=None)], "2024-06-15")
    assert report["entries"][0]["customer_name"] == "Okänd kund"


class TestAsOfADate:
  """The ledger as it stood on 2024-06-15 (#1020)."""

  async def test_reopens_an_invoice_paid_after_the_date(self, books: Books) -> None:
    paid = invoice("F001", 5000, paid_amount=5000, paid_at="2024-07-01T10:00:00Z", status="paid")
    report = await ledger(books, [paid], "2024-06-15", invoice_payments=[{"invoice_id": "F001", "amount": 5000, "payment_date": "2024-07-01"}])
    row = rows_of(report)["F001"]
    assert (row["outstanding"], row["paid_amount"]) == (5000, 0)
    assert (report["total_outstanding"], report["unpaid_count"]) == (5000, 1)

  async def test_counts_the_payments_up_to_the_date_only(self, books: Books) -> None:
    paid = invoice("F001", 10000, paid_amount=10000, paid_at="2024-07-05T10:00:00Z", status="paid")
    payments = [
      {"invoice_id": "F001", "amount": 4000, "payment_date": "2024-06-10"},
      {"invoice_id": "F001", "amount": 6000, "payment_date": "2024-07-05"},
    ]
    report = await ledger(books, [paid], "2024-06-15", invoice_payments=payments)
    row = rows_of(report)["F001"]
    assert (row["paid_amount"], row["outstanding"], report["total_outstanding"]) == (4000, 6000, 6000)

  async def test_keeps_an_invoice_written_off_after_the_date_and_drops_one_written_off_by_then(self, books: Books) -> None:
    def decision(name: str, number: str, day: str, reverses: str | None = None) -> Row:
      kind = "annulled" if reverses else "confirmed"
      return {"id": name, "invoice_id": number, "kind": kind, "reverses_id": reverses, "entry_date": day}

    report = await ledger(
      books,
      [
        invoice("F001", 5000, status="written_off"),
        invoice("F002", 3000, paid_amount=1000, status="written_off"),
        # Its loss was annulled again before the date.
        invoice("F003", 2000, status="written_off"),
      ],
      "2024-06-15",
      invoice_payments=[{"invoice_id": "F002", "amount": 1000, "payment_date": "2024-06-01"}],
      invoice_write_offs=[
        decision("w-1", "F001", "2024-06-01"),
        decision("w-2", "F002", "2024-07-01"),
        decision("w-3", "F003", "2024-05-01"),
        decision("w-4", "F003", "2024-06-10", "w-3"),
      ],
    )
    assert sorted(rows_of(report)) == ["F002", "F003"]
    assert report["total_outstanding"] == 4000

  async def test_skips_an_invoice_settled_by_the_date(self, books: Books) -> None:
    settled = invoice("F001", 1000, paid_amount=1000, paid_at="2024-06-01T10:00:00Z", status="paid")
    report = await ledger(books, [settled, invoice("F002", 2000)], "2024-06-15")
    assert open_amounts(report) == {"F002": 2000}
    assert (report["total_outstanding"], report["unpaid_count"]) == (2000, 1)

  async def test_falls_back_to_paid_at_without_payment_rows(self, books: Books) -> None:
    paid = invoice("F001", 3000, paid_amount=3000, paid_at="2024-08-01T10:00:00Z", status="paid")
    report = await ledger(books, [paid], "2024-06-15")
    assert open_amounts(report) == {"F001": 3000}
    assert report["total_outstanding"] == 3000

  async def test_keeps_a_partial_payment_nothing_dates(self, books: Books) -> None:
    report = await ledger(books, [invoice("F001", 3000, paid_amount=1000)], "2024-06-15")
    assert open_amounts(report) == {"F001": 2000}
    assert report["total_outstanding"] == 2000


class TestPartiallyPaid:
  """15 625 invoiced, 15 000 paid on 2026-07-01, 625 still open: the ledger once dropped it entirely."""

  INVOICE = invoice(
    "2026024",
    15625,
    paid_amount=15000,
    remaining_amount=625,
    invoice_date="2026-06-01",
    due_date="2026-07-01",
    status="partially_paid",
    customer_name="Kunden AB",
  )
  PAYMENT: Row = {"invoice_id": "2026024", "amount": 15000, "payment_date": "2026-07-01"}

  @pytest.fixture(autouse=True)
  def today(self, monkeypatch: pytest.MonkeyPatch) -> None:
    pin_today(monkeypatch, "2026-09-28")

  async def test_the_live_view_lists_the_unpaid_remainder(self, books: Books) -> None:
    report = await ledger(books, [self.INVOICE])
    [entry] = report["entries"]
    [row] = entry["invoices"]
    assert entry["customer_name"] == "Kunden AB"
    assert [row[key] for key in ("total", "paid_amount", "outstanding", "outstanding_sek")] == [15625, 15000, 625, 625]
    # 89 days overdue.
    assert entry["days_61_90"] == 625
    assert [report[key] for key in ("total_outstanding", "total_overdue", "unpaid_count")] == [625, 625, 1]

  async def test_before_the_payment_the_whole_total_is_open(self, books: Books) -> None:
    report = await ledger(books, [self.INVOICE], "2026-06-30", invoice_payments=[self.PAYMENT])
    row = rows_of(report)["2026024"]
    assert (row["paid_amount"], row["outstanding"], report["total_outstanding"]) == (0, 15625, 15625)

  async def test_from_the_payment_date_the_remainder_is_open(self, books: Books) -> None:
    report = await ledger(books, [self.INVOICE], "2026-07-01", invoice_payments=[self.PAYMENT])
    row = rows_of(report)["2026024"]
    assert (row["paid_amount"], row["outstanding"], report["total_outstanding"], report["unpaid_count"]) == (15000, 625, 625, 1)


class TestMigratedCreditNotes:
  """The provider migration imports every kreditfaktura as 'credited' with nothing paid or remaining; Fortknox's own are 'sent'."""

  @staticmethod
  def migrated(number: str, total: int, credited: str | None = None) -> Row:
    return invoice(number, total, remaining_amount=0, status="credited", credited_invoice_id=credited)

  async def test_leaves_out_an_unlinked_one_whose_original_was_imported_as_paid(self, books: Books) -> None:
    report = await ledger(books, [self.migrated("6", -11615)])
    assert (report["entries"], report["total_outstanding"], report["unpaid_count"]) == ([], 0, 0)

  async def test_leaves_out_a_linked_one_whose_original_is_credited_and_paid(self, books: Books) -> None:
    report = await ledger(books, [invoice("10", 5000, paid_amount=5000, status="credited"), self.migrated("cn", -5000, "10")])
    assert (report["entries"], report["total_outstanding"]) == ([], 0)

  async def test_counts_a_partial_credit_the_provider_netted_into_the_original_once(self, books: Books) -> None:
    report = await ledger(books, [invoice("5922", 9694, paid_amount=4847), self.migrated("cn", -4847, "5922")])
    assert report["total_outstanding"] == 4847
    assert list(rows_of(report)) == ["5922"]

  async def test_keeps_the_customers_open_invoices(self, books: Books) -> None:
    report = await ledger(books, [invoice("12", 1000), self.migrated("cn", -11615)])
    assert report["total_outstanding"] == 1000
    assert list(rows_of(report)) == ["12"]

  async def test_does_not_touch_one_issued_here(self, books: Books) -> None:
    report = await ledger(books, [invoice("13", 1000, paid_amount=1000, status="credited"), invoice("14", -1000, credited_invoice_id="13")])
    assert report["total_outstanding"] == -1000


class TestCreditNoteSetOffAgainstANewInvoice:
  """crm#1059: F-1 was paid, then credited in full by KR-F-1, and the 40 000 credit settles part of F-2 by linking KR-F-1's own
  verifikat to it. 1510 stands at F-2's remaining 10 000; the set-off is only the payment row naming the credit note's verifikat."""

  ORIGINAL = invoice(
    "F-1",
    40000,
    paid_amount=40000,
    paid_at="2026-09-05T12:00:00Z",
    invoice_date="2026-09-01",
    due_date="2026-10-01",
    status="credited",
    journal_entry_id="je-orig",
  )
  CREDIT_NOTE = invoice(
    "KR-F-1",
    -40000,
    paid_amount=None,
    remaining_amount=0,
    invoice_date="2026-09-10",
    due_date="2026-09-10",
    credited_invoice_id="F-1",
    journal_entry_id="je-cn",
  )
  NEW = invoice(
    "F-2",
    50000,
    paid_amount=40000,
    remaining_amount=10000,
    invoice_date="2026-09-20",
    due_date="2026-10-20",
    status="partially_paid",
    journal_entry_id="je-new",
  )
  SET_OFF: Row = {"id": "pay-setoff", "invoice_id": "F-2", "journal_entry_id": "je-cn", "amount": 40000, "payment_date": "2026-09-10"}
  FIRST_PAYMENT: Row = {"invoice_id": "F-1", "amount": 40000, "payment_date": "2026-09-05"}

  @pytest.fixture(autouse=True)
  def today(self, monkeypatch: pytest.MonkeyPatch) -> None:
    pin_today(monkeypatch, "2026-10-10")

  async def test_the_used_credit_is_no_longer_open(self, books: Books) -> None:
    report = await ledger(books, [self.ORIGINAL, self.CREDIT_NOTE, self.NEW], invoice_payments=[self.SET_OFF])
    rows = rows_of(report)
    assert len(report["entries"]) == 1
    assert [rows["KR-F-1"][key] for key in ("total", "outstanding", "outstanding_sek", "paid_amount")] == [-40000, 0, 0, -40000]
    assert rows["F-2"]["outstanding"] == 10000
    assert (report["total_outstanding"], report["unpaid_count"]) == (10000, 1)

  async def test_a_credit_used_in_part_keeps_its_rest_open(self, books: Books) -> None:
    report = await ledger(books, [self.ORIGINAL, self.CREDIT_NOTE], invoice_payments=[{**self.SET_OFF, "amount": 25000}])
    assert open_amounts(report)["KR-F-1"] == -15000
    assert report["total_outstanding"] == -15000

  async def test_a_verifikat_linked_to_two_invoices_shows_on_the_credit_note(self, books: Books) -> None:
    """The credit used twice reads +40 000 on its own row, so the total still ties out with 1510 at 70 000."""
    third = invoice(
      "F-3",
      60000,
      paid_amount=40000,
      remaining_amount=20000,
      invoice_date="2026-09-25",
      due_date="2026-10-25",
      status="partially_paid",
      journal_entry_id="je-third",
    )
    twice = [self.SET_OFF, {**self.SET_OFF, "id": "pay-setoff-2", "invoice_id": "F-3"}]
    report = await ledger(books, [self.ORIGINAL, self.CREDIT_NOTE, self.NEW, third], invoice_payments=twice)
    assert open_amounts(report) == {"KR-F-1": 40000, "F-2": 10000, "F-3": 20000}
    assert report["total_outstanding"] == 70000

  async def test_before_the_new_invoice_the_credit_is_open(self, books: Books) -> None:
    report = await ledger(books, [self.ORIGINAL, self.CREDIT_NOTE, self.NEW], "2026-09-15", invoice_payments=[self.FIRST_PAYMENT, self.SET_OFF])
    assert open_amounts(report)["KR-F-1"] == -40000
    assert report["total_outstanding"] == -40000

  async def test_after_the_set_off_the_ledger_matches_1510(self, books: Books) -> None:
    report = await ledger(books, [self.ORIGINAL, self.CREDIT_NOTE, self.NEW], "2026-09-30", invoice_payments=[self.FIRST_PAYMENT, self.SET_OFF])
    assert open_amounts(report) == {"KR-F-1": 0, "F-2": 10000}
    assert report["total_outstanding"] == 10000

  async def test_an_empty_report_when_the_set_offs_cannot_be_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ar_ledger, "fetch_ar_ledger_invoices", AsyncMock(side_effect=RuntimeError("boom")))
    report = await ledger(books, [self.ORIGINAL, self.CREDIT_NOTE, self.NEW], invoice_payments=[self.SET_OFF])
    assert (report["entries"], report["total_outstanding"]) == ([], 0)


class TestRotRutAwaitingSkatteverket:
  """10 000 invoiced, 3 000 of it a deduction on 1513, the buyer's 7 000 paid on 2025-03-01. Skatteverket's 3 000 is open until the
  payout verifikat of 2025-05-10."""

  RUT = invoice(
    "F-RUT",
    10000,
    id="inv-rut",
    paid_amount=7000,
    paid_at="2025-03-01T12:00:00Z",
    invoice_date="2025-02-01",
    due_date="2025-03-01",
    deduction_total=3000,
    deduction_reclaimed_total=0,
    status="paid",
  )
  PLAIN = invoice("F-PLAIN", 1250, invoice_date="2025-02-01", due_date="2025-03-01", deduction_total=0)
  PAYMENT: Row = {"invoice_id": "inv-rut", "amount": 7000, "payment_date": "2025-03-01"}

  @pytest.fixture(autouse=True)
  def today(self, monkeypatch: pytest.MonkeyPatch) -> None:
    pin_today(monkeypatch, "2025-09-01")

  async def test_a_paid_invoice_is_read_live_only_for_its_deduction(self, books: Books) -> None:
    report = await ledger(books, [self.RUT, {**self.PLAIN, "status": "paid", "paid_amount": 1250}])
    assert list(rows_of(report)) == ["F-RUT"]

  async def test_an_unsettled_begaran_leaves_the_deduction_open(self, books: Books) -> None:
    report = await ledger(books, [self.RUT, self.PLAIN])
    rows = rows_of(report)
    assert [rows["F-RUT"][key] for key in ("total", "paid_amount", "outstanding", "outstanding_sek")] == [10000, 7000, 3000, 3000]
    assert [rows["F-PLAIN"][key] for key in ("total", "paid_amount", "outstanding")] == [1250, 0, 1250]
    assert (report["total_outstanding"], report["unpaid_count"]) == (4250, 2)

  async def test_a_begaran_settled_in_full_leaves_nothing(self, books: Books) -> None:
    report = await ledger(books, [self.RUT, self.PLAIN], **payout("paid", 3000, "2025-05-10"))
    assert list(rows_of(report)) == ["F-PLAIN"]
    assert (report["total_outstanding"], report["unpaid_count"]) == (1250, 1)

  async def test_a_partly_paid_begaran_leaves_the_refused_remainder(self, books: Books) -> None:
    report = await ledger(books, [self.RUT], **payout("partially_paid", 2000, "2025-05-10"))
    row = rows_of(report)["F-RUT"]
    assert (row["outstanding"], row["paid_amount"], report["total_outstanding"]) == (1000, 9000, 1000)

  async def test_a_reclaimed_remainder_counts_once_as_the_buyers(self, books: Books) -> None:
    reclaimed = {**self.RUT, "deduction_reclaimed_total": 1000, "status": "partially_paid", "paid_at": None}
    report = await ledger(books, [reclaimed], **payout("partially_paid", 2000, "2025-05-10"))
    assert (open_amounts(report), report["total_outstanding"]) == ({"F-RUT": 1000}, 1000)

  async def test_a_reclaimed_remainder_the_buyer_paid_leaves_nothing(self, books: Books) -> None:
    settled = {**self.RUT, "paid_amount": 8000, "deduction_reclaimed_total": 1000}
    report = await ledger(books, [settled], **payout("partially_paid", 2000, "2025-05-10"))
    assert (report["entries"], report["total_outstanding"]) == ([], 0)

  async def test_the_day_before_the_payout_the_deduction_is_open(self, books: Books) -> None:
    report = await ledger(books, [self.RUT], "2025-05-09", invoice_payments=[self.PAYMENT], **payout("paid", 3000, "2025-05-10"))
    row = rows_of(report)["F-RUT"]
    assert (row["outstanding"], row["paid_amount"], report["total_outstanding"]) == (3000, 7000, 3000)

  async def test_on_the_payout_date_the_invoice_is_gone(self, books: Books) -> None:
    report = await ledger(books, [self.RUT], "2025-05-10", invoice_payments=[self.PAYMENT], **payout("paid", 3000, "2025-05-10"))
    assert (report["entries"], report["total_outstanding"]) == ([], 0)

  async def test_before_the_buyer_paid_the_whole_invoice_is_open(self, books: Books) -> None:
    report = await ledger(books, [self.RUT], "2025-02-15", invoice_payments=[self.PAYMENT], **payout("paid", 3000, "2025-05-10"))
    row = rows_of(report)["F-RUT"]
    assert (row["outstanding"], row["paid_amount"]) == (10000, 0)


class TestCreditedPairs:
  """crm#1537: a credited invoice and its credit note read as one."""

  OPEN = invoice("F010", 500, invoice_date="2026-09-01", due_date="2026-10-01")

  @staticmethod
  def original(total: int, **columns: Any) -> Row:
    return invoice("F001", total, **{"invoice_date": "2026-06-01", "due_date": "2026-07-01", "status": "credited", **columns})

  @staticmethod
  def credit_note(total: int, **columns: Any) -> Row:
    return invoice("KR001", total, **{"invoice_date": "2026-10-20", "due_date": "2026-10-20", "credited_invoice_id": "F001", **columns})

  async def test_a_full_credit_lists_neither_row_beside_another_open_invoice(self, books: Books) -> None:
    report = await ledger(books, [self.original(1000), self.credit_note(-1000), self.OPEN])
    [entry] = report["entries"]
    assert list(rows_of(report)) == ["F010"]
    overdue = sum(entry[bucket] for bucket in ("days_1_30", "days_31_60", "days_61_90", "days_90_plus"))
    assert overdue == entry["total_outstanding"] - entry["current"]
    assert (entry["total_outstanding"], report["total_outstanding"], report["unpaid_count"]) == (500, 500, 1)

  async def test_the_rest_of_a_partial_credit_stays_on_the_original(self, books: Books) -> None:
    report = await ledger(books, [self.original(1000), self.credit_note(-400)], "2026-10-25")
    [entry] = report["entries"]
    [row] = entry["invoices"]
    assert [row[key] for key in ("invoice_id", "outstanding", "outstanding_sek", "paid_amount")] == [ref("F001"), 600, 600, 400]
    assert row["days_overdue"] > 90
    assert (entry["days_90_plus"], entry["current"], report["total_outstanding"]) == (600, 0, 600)

  async def test_a_credit_above_what_the_original_owes_is_owed_back(self, books: Books) -> None:
    report = await ledger(books, [self.original(1000, paid_amount=1000), self.credit_note(-1000)])
    assert (open_amounts(report), report["total_outstanding"]) == ({"KR001": -1000}, -1000)

  async def test_a_credit_applies_only_to_the_invoice_it_credits_at_the_same_rate(self, books: Books) -> None:
    euro = {"currency": "EUR"}
    report = await ledger(
      books,
      [
        self.original(1000),
        self.credit_note(-1000, credited_invoice_id="elsewhere"),
        self.original(100, id="inv-eur", invoice_number="F-EUR", exchange_rate=11, **euro),
        self.credit_note(-100, id="kr-eur", invoice_number="KR-EUR", exchange_rate=11.5, credited_invoice_id="inv-eur", **euro),
      ],
    )
    assert sorted(rows_of(report)) == ["F-EUR", "F001", "KR-EUR", "KR001"]
    assert report["total_outstanding"] == -50

  async def test_the_pair_is_listed_unpaired_with_the_same_total_when_the_link_cannot_be_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credited_pairs, "text", lambda _sql: text("SELECT id, credited_invoice_id FROM no_such_table WHERE :c = :c OR :ids = :ids"))
    report = await ledger(books, [self.original(1000), self.credit_note(-1000), self.OPEN])
    assert sorted(rows_of(report)) == ["F001", "F010", "KR001"]
    assert report["total_outstanding"] == 500
