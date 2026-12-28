"""Port of src/lib/reports/__tests__/periodisk-sammanstallning.test.ts, on booked verifikat and register invoices where the TS
queued a mocked client's answers: the ruta drill-down and the momsdeklaration are the real ones."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import ANY, AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import journal_entry_references as references
from api.reports import periodisk_sammanstallning as ps
from api.reports.period_dates import calculate_period_dates, format_period_label
from api.reports.periodisk_sammanstallning_csv import PsCsvBuildError, build_periodisk_sammanstallning_csv
from api.reports.vat_accounts import VAT_SETTLEMENT_NET_ACCOUNTS
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.reports.conftest import Books, rebuild_summaries
from sqlalchemy import text

FILER = {
  "organization_number": "5560000167",
  "contact_name": "Test Person",
  "contact_phone": "0123-45690",
  "contact_email": "ps@example.com",
}
GONE = str(uuid4())


@dataclass
class EuBooks:
  """The books of an EU seller over 2025 and 2026. A sale's amounts are what it credits to each account, against 1510."""

  books: Books
  year_2025: Any
  _customers: dict[str, str] = field(default_factory=dict)
  _numbers: int = 0

  async def buyer(self, key: str = "DE Customer", country: str | None = "DE", vat_number: str | None = "DE123456789", **columns: Any) -> str:
    """A VIES-validated EU customer, made once per name."""
    if key not in self._customers:
      validated = {"vat_number_validated": True, "vat_number_validated_at": datetime.now(UTC)}
      self._customers[key] = await self.books.insert(
        "customers", **{"name": key, "customer_type": "eu_business", "country": country, "vat_number": vat_number, **validated, **columns}
      )
    return self._customers[key]

  async def invoice(self, customer: str | None = None, **columns: Any) -> str:
    self._numbers += 1
    return await self.books.invoice(customer or await self.buyer(), f"F-{self._numbers}", 0, **columns)

  async def book(self, day: str, amounts: Mapping[str, Any], **columns: Any) -> str:
    lines = []
    for account, amount in amounts.items():
      net = Decimal(str(amount))
      debit, credit = max(-net, Decimal(0)), max(net, Decimal(0))
      lines += [(account, debit, credit), ("1510", credit, debit)]
    period = self.year_2025 if day < "2026" else self.books.period_id
    return await self.books.verifikat(day, *lines, **{"fiscal_period_id": period, **columns})

  async def invoiced(self, amounts: Mapping[str, Any], customer: str | None = None, *, day: str = "2025-05-15", **columns: Any) -> str:
    """The engine's own verifikat of a register invoice."""
    invoice = await self.invoice(customer)
    return await self.book(day, amounts, **{"source_type": "invoice_created", "source_id": invoice, **columns})

  async def credited(self, amounts: Mapping[str, Any], customer: str | None = None) -> str:
    return await self.invoiced(amounts, customer, day="2025-05-20", source_type="credit_note")

  async def storno(self, of: str, amounts: Mapping[str, Any], *, day: str = "2025-05-25", **columns: Any) -> str:
    return await self.book(day, amounts, source_type="storno", reverses_id=of, **columns)

  async def correction(self, of: str, amounts: Mapping[str, Any], *, day: str = "2025-05-25", **columns: Any) -> str:
    return await self.book(day, amounts, source_type="correction", correction_of_id=of, **columns)

  async def payment(self, invoice: str, entry: str) -> None:
    await self.books.insert("invoice_payments", invoice_id=invoice, journal_entry_id=entry, payment_date="2025-05-15", amount=1)

  async def report(self, period: int = 5, period_type: str = "monthly", year: int = 2025) -> dict[str, Any]:
    return await ps.generate_periodisk_sammanstallning(self.books.session, self.books.company_id, period_type, year, period)

  async def reconciled(self, period: int = 5, period_type: str = "monthly") -> dict[str, Any]:
    report = await self.report(period, period_type)
    return await ps.reconcile_ps_against_vat_declaration(self.books.session, self.books.company_id, report)

  async def unattributed(self, start: str, end: str) -> list[dict[str, Any]]:
    return await ps.find_unattributed_eu_sales(self.books.session, self.books.company_id, start, end)


@pytest_asyncio.fixture
async def eu(books: Books, accounted_sql: None) -> EuBooks:
  year = await insert_fiscal_period(books.session, books.user_id, books.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  return EuBooks(books, year)


@pytest.fixture
def declaration(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """get_vat_ruta_source_lines, the declaration's drill-down, its calls recorded."""
  spy = AsyncMock(side_effect=ps.get_vat_ruta_source_lines)
  monkeypatch.setattr(ps, "get_vat_ruta_source_lines", spy)
  return spy


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """The register's links looked up for verifikat the engine did not tag with their invoice."""
  spy = AsyncMock(side_effect=references.get_invoice_references_for_journal_entries)
  monkeypatch.setattr(references, "get_invoice_references_for_journal_entries", spy)
  return spy


@pytest.fixture
def buyers(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """The load of the invoices' customers, its calls recorded."""
  spy = AsyncMock(side_effect=ps._invoice_customers)
  monkeypatch.setattr(ps, "_invoice_customers", spy)
  return spy


def codes(report: Mapping[str, Any]) -> list[str]:
  return [warning["code"] for warning in report["warnings"]]


def finding(report: Mapping[str, Any], code: str) -> dict[str, Any]:
  return next(warning for warning in report["warnings"] if warning["code"] == code)


def filed(report: Mapping[str, Any]) -> list[tuple[str, str, int, int, int]]:
  """The rows: (country, VAT number, services, goods, triangulation)."""
  return [(r["country"], r["vatNumber"], r["services"], r["goods"], r["triangulation"]) for r in report["rows"]]


def text_like(message: str) -> str:
  return message.replace("\u00a0", " ").replace("\u202f", " ")


@pytest.mark.parametrize(
  ("asked", "start", "end"),
  [
    (("monthly", 2025, 1), "2025-01-01", "2025-01-31"),
    (("monthly", 2025, 12), "2025-12-01", "2025-12-31"),
    (("quarterly", 2025, 2), "2025-04-01", "2025-06-30"),
    (("quarterly", 2025, 4), "2025-10-01", "2025-12-31"),
  ],
)
def test_the_dates_of_a_period(asked: tuple[Any, int, int], start: str, end: str) -> None:
  assert calculate_period_dates(*asked) == (start, end)


@pytest.mark.parametrize(("asked", "label"), [(("monthly", 2025, 5), "Maj 2025"), (("quarterly", 2025, 2), "Kvartal 2 2025")])
def test_the_label_of_a_period(asked: tuple[Any, int, int], label: str) -> None:
  assert format_period_label(*asked) == label


@pytest.mark.parametrize(
  ("raw", "number"),
  [
    ("SE556677889901", "556677889901"),
    ("  de 123456789  ", "123456789"),
    ("EL123456789", "123456789"),
    ("556677889901", "556677889901"),
    (None, ""),
    ("", ""),
  ],
)
def test_a_vat_number_without_its_country_prefix(raw: str | None, number: str) -> None:
  assert ps.normalize_vat_number(raw) == number


@pytest.mark.asyncio
class TestGenerate:
  async def test_an_empty_period_has_no_rows_and_no_warnings(self, eu: EuBooks, links: AsyncMock) -> None:
    report = await eu.report()
    assert (report["rows"], report["warnings"]) == ([], [])
    assert (report["totals"]["rowCount"], report["totals"]["grand"]) == (0, 0)
    assert report["period"]["label"] == "Maj 2025"
    links.assert_not_awaited()

  async def test_a_service_sale_is_one_row_under_services_only(self, eu: EuBooks, links: AsyncMock) -> None:
    await eu.invoiced({"3308": 10_000})
    report = await eu.report()
    assert filed(report) == [("DE", "123456789", 10_000, 0, 0)]
    assert report["totals"] == {"services": 10_000, "goods": 0, "triangulation": 0, "grand": 10_000, "rowCount": 1}
    assert report["warnings"] == []
    # The engine's own verifikat names its invoice.
    links.assert_not_awaited()

  async def test_the_invoices_of_one_customer_add_up(self, eu: EuBooks) -> None:
    for amount in (4_000, 3_500, 2_500):
      await eu.invoiced({"3308": amount})
    assert filed(await eu.report()) == [("DE", "123456789", 10_000, 0, 0)]

  async def test_services_and_goods_to_one_customer_share_a_row(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 7_000})
    await eu.invoiced({"3108": 5_000})
    assert filed(await eu.report()) == [("DE", "123456789", 7_000, 5_000, 0)]

  async def test_a_credit_note_nets_against_the_original(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 10_000})
    await eu.credited({"3308": -3_000})
    assert filed(await eu.report()) == [("DE", "123456789", 7_000, 0, 0)]

  async def test_a_sale_credited_in_full_is_excluded_with_a_warning(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 10_000})
    await eu.credited({"3308": -10_000})
    report = await eu.report()
    assert (report["rows"], codes(report)) == ([], ["ZERO_NET_EXCLUDED"])

  async def test_a_customer_without_a_country_blocks_its_row(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 5_000}, await eu.buyer("No Country", None, "DE123"))
    report = await eu.report()
    assert finding(report, "MISSING_COUNTRY")["level"] == "error"
    assert report["rows"][0]["hasBlockingIssue"] is True

  async def test_a_customer_without_a_vat_number_blocks_its_row(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 5_000}, await eu.buyer("No VAT", "DE", None, vat_number_validated=False, vat_number_validated_at=None))
    report = await eu.report()
    assert finding(report, "MISSING_VAT_NUMBER")["level"] == "error"
    assert report["rows"][0]["hasBlockingIssue"] is True

  async def test_a_vat_prefix_of_another_country_is_a_warning(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 5_000}, await eu.buyer("Mixed", "DE", "FR123456"))
    report = await eu.report()
    assert codes(report) == ["COUNTRY_PREFIX_MISMATCH"]
    assert len(report["rows"]) == 1

  async def test_a_country_outside_the_eu_blocks_its_row(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 5_000}, await eu.buyer("US Co", "US", "US123"))
    report = await eu.report()
    assert codes(report) == ["NON_EU_COUNTRY_ON_EU_ACCOUNT"]
    assert report["rows"][0]["hasBlockingIssue"] is True

  async def test_greece_is_filed_as_el(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 4_200}, await eu.buyer("Hellas", "GR", "EL123456"))
    assert filed(await eu.report()) == [("EL", "123456", 4_200, 0, 0)]

  async def test_goods_in_a_quarterly_list_are_an_error(self, eu: EuBooks) -> None:
    await eu.invoiced({"3108": 9_000})
    assert codes(await eu.report(2, "quarterly")) == ["GOODS_SOLD_WITH_QUARTERLY_PERIOD"]

  async def test_the_rows_are_in_country_order(self, eu: EuBooks) -> None:
    for country, number, amount in (("FR", "FR999", 1_000), ("DE", "DE888", 2_000), ("AT", "ATU111", 3_000)):
      await eu.invoiced({"3308": amount}, await eu.buyer(country, country, number))
    assert [row["country"] for row in (await eu.report())["rows"]] == ["AT", "DE", "FR"]

  @pytest.mark.parametrize("source_id", [GONE, None], ids=["unknown", "none"])
  async def test_an_engine_verifikat_whose_invoice_is_gone_is_an_error(self, eu: EuBooks, source_id: str | None) -> None:
    await eu.book("2025-05-15", {"3308": 5_000}, source_type="invoice_created", source_id=source_id)
    report = await eu.report()
    assert [(w["code"], w["level"]) for w in report["warnings"]] == [("CUSTOMER_NOT_FOUND", "error")]
    assert [row["hasBlockingIssue"] for row in report["rows"]] == [True]

  async def test_refuses_a_yearly_list(self, eu: EuBooks) -> None:
    with pytest.raises(ValueError, match="Invalid PS periodType: yearly"):
      await eu.report(1, "yearly")


@pytest.mark.asyncio
class TestInvoiceLinksBeyondTheEnginesOwn:
  async def test_an_imported_sale_is_filed_through_the_invoices_payment(self, eu: EuBooks) -> None:
    await eu.payment(await eu.invoice(), await eu.book("2025-05-15", {"3308": 12_000}, source_type="import"))
    report = await eu.report()
    assert report["warnings"] == []
    assert filed(report) == [("DE", "123456789", 12_000, 0, 0)]
    assert report["totals"]["services"] == 12_000

  async def test_a_manual_verifikat_is_filed_through_the_invoices_own_link(self, eu: EuBooks) -> None:
    await eu.invoice(journal_entry_id=await eu.book("2025-05-15", {"3308": 8_000}))
    report = await eu.report()
    assert report["warnings"] == []
    assert filed(report) == [("DE", "123456789", 8_000, 0, 0)]

  async def test_a_kontantmetod_payment_is_filed_by_its_source(self, eu: EuBooks, links: AsyncMock) -> None:
    await eu.invoiced({"3308": 6_000}, source_type="invoice_cash_payment")
    report = await eu.report()
    assert report["warnings"] == []
    assert filed(report) == [("DE", "123456789", 6_000, 0, 0)]
    links.assert_not_awaited()

  async def test_an_imported_sale_no_invoice_points_at_is_reported(self, eu: EuBooks) -> None:
    loose = await eu.book("2025-05-15", {"3308": 9_000}, source_type="import")
    report = await eu.report()
    assert report["rows"] == []
    assert [(w["level"], w["code"], w["journalEntryId"], w["amount"]) for w in report["warnings"]] == [("warning", "UNATTRIBUTED_EU_SALE", loose, 9_000)]

  async def test_an_engine_invoice_and_a_linked_import_share_the_customers_row(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 4_000})
    await eu.payment(await eu.invoice(), await eu.book("2025-05-15", {"3308": 6_000}, source_type="import"))
    report = await eu.report()
    assert filed(report) == [("DE", "123456789", 10_000, 0, 0)]
    assert report["warnings"] == []

  async def test_a_payment_row_on_an_engine_verifikat_does_not_count_it_twice(self, eu: EuBooks) -> None:
    invoice = await eu.invoice()
    await eu.payment(invoice, await eu.book("2025-05-15", {"3308": 6_000}, source_type="invoice_cash_payment", source_id=invoice))
    await eu.payment(invoice, await eu.book("2025-05-15", {"3308": 1_000}, source_type="import"))
    assert filed(await eu.report()) == [("DE", "123456789", 7_000, 0, 0)]


@pytest.mark.asyncio
class TestReconcile:
  async def test_a_quarterly_list_is_held_against_the_quarters_rutor(self, eu: EuBooks) -> None:
    manual = await eu.book("2025-06-15", {"3308": "4431.88"}, voucher_number=66)
    report = await eu.reconciled(2, "quarterly")
    assert (report["reconciliation"]["ruta39"], report["reconciliation"]["matches"]) == (4_432, False)
    unattributed = finding(report, "UNATTRIBUTED_EU_SALE")
    assert {key: unattributed[key] for key in ("voucher", "ruta", "resolveWith", "journalEntryId")} == {
      "voucher": "A66",
      "ruta": "39",
      "resolveWith": "register_booked_invoice",
      "journalEntryId": manual,
    }
    difference = finding(report, "RUTA_DIFFERENCE")
    assert (difference["level"], difference["ruta"], difference["amount"]) == ("warning", "39", 4_432)
    assert "ruta 39" in difference["message"] and "A66" in difference["message"]
    # Never a new refusal.
    assert [w for w in report["warnings"] if w["level"] == "error"] == []

  async def test_matches_when_the_buyers_carry_the_whole_ruta(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 15_000})
    report = await eu.reconciled()
    assert report["reconciliation"] == {"ruta39": 15_000, "ruta35": 0, "ruta38": 0, "matches": True, "tolerance": 1}
    assert codes(report) == []

  async def test_names_no_verifikat_when_the_difference_has_another_cause(self, eu: EuBooks) -> None:
    await eu.invoiced({"3108": 10_000})
    # Declared, but left out of the list for its two buyers.
    settlement = await eu.book("2025-05-15", {"3108": 2_000}, source_type="import")
    await eu.payment(await eu.invoice(), settlement)
    await eu.payment(await eu.invoice(await eu.buyer("FR Customer", "FR", "FR999")), settlement)
    difference = finding(await eu.reconciled(), "RUTA_DIFFERENCE")
    assert (difference["ruta"], difference["amount"]) == ("35", 2_000)
    assert "Kontrollera bokföringen" in difference["message"]


@pytest.mark.asyncio
class TestCountryNamesTypedByHand:
  async def test_a_country_name_reads_as_its_code(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 15_000}, await eu.buyer(country="Germany"))
    report = await eu.report()
    assert report["warnings"] == []
    assert filed(report) == [("DE", "123456789", 15_000, 0, 0)]

  async def test_a_name_the_register_does_not_know_is_named(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 15_000}, await eu.buyer(country="Atlantis"))
    assert "ATLANTIS" in finding(await eu.report(), "NON_EU_COUNTRY_ON_EU_ACCOUNT")["message"]


@pytest.mark.asyncio
class TestOneVerifikatSettlingSeveralInvoices:
  async def settle(self, eu: EuBooks, amounts: Mapping[str, Any], *customers: str) -> str:
    entry = await eu.book("2025-05-15", amounts, source_type="import", voucher_number=7)
    for customer in customers:
      await eu.payment(await eu.invoice(customer), entry)
    return entry

  async def test_one_customer_is_filed_once_in_full(self, eu: EuBooks) -> None:
    buyer = await eu.buyer()
    await self.settle(eu, {"3308": 10_000}, buyer, buyer)
    report = await eu.report()
    assert report["warnings"] == []
    assert filed(report) == [("DE", "123456789", 10_000, 0, 0)]

  async def test_two_customers_block_the_list_and_the_amount_is_left_out(self, eu: EuBooks) -> None:
    entry = await self.settle(eu, {"3308": 6_000, "3108": 4_000}, await eu.buyer(), await eu.buyer("FR Customer", "FR", "FR999"))
    report = await eu.report()
    assert (report["rows"], report["totals"]["grand"]) == ([], 0)
    # Once, though the verifikat has two EU lines.
    (warning,) = report["warnings"]
    assert (warning["level"], warning["code"], warning["journalEntryId"], warning["amount"]) == ("error", "MIXED_CUSTOMER_SETTLEMENT", entry, 10_000)
    assert "A7" in warning["message"] and "2 olika kunder" in warning["message"]

  async def test_two_customers_with_one_vat_number_are_still_two(self, eu: EuBooks) -> None:
    await self.settle(eu, {"3308": 10_000}, await eu.buyer(), await eu.buyer("DE Customer, again"))
    report = await eu.report()
    assert (report["rows"], codes(report)) == ([], ["MIXED_CUSTOMER_SETTLEMENT"])

  async def test_an_engine_verifikat_is_never_a_settlement(self, eu: EuBooks) -> None:
    entry = await eu.invoiced({"3308": 5_000}, source_type="invoice_cash_payment")
    await eu.payment(await eu.invoice(await eu.buyer("FR Customer", "FR", "FR999")), entry)
    report = await eu.report()
    assert report["warnings"] == []
    assert filed(report) == [("DE", "123456789", 5_000, 0, 0)]


@pytest.mark.asyncio
class TestStornoAndRattelseChains:
  async def test_a_reversed_sale_and_its_storno_net_to_nothing(self, eu: EuBooks) -> None:
    invoice = await eu.invoice()
    sale = await eu.book("2025-05-15", {"3308": 10_000}, source_type="invoice_created", source_id=invoice, status="reversed")
    await eu.storno(sale, {"3308": -10_000}, source_id=invoice)
    report = await eu.report()
    assert (report["rows"], report["totals"]["grand"], codes(report)) == ([], 0, ["ZERO_NET_EXCLUDED"])
    assert "makulering" in report["warnings"][0]["message"]

  async def test_a_corrected_sale_is_filed_once_at_the_corrected_amount(self, eu: EuBooks) -> None:
    sale = await eu.invoiced({"3308": 10_000}, status="reversed")
    await eu.storno(sale, {"3308": -10_000})
    await eu.correction(sale, {"3308": 12_000})
    report = await eu.report()
    assert report["warnings"] == []
    assert filed(report) == [("DE", "123456789", 12_000, 0, 0)]

  async def test_a_later_storno_is_filed_under_the_originals_customer(self, eu: EuBooks) -> None:
    sale = await eu.invoiced({"3308": 10_000}, status="reversed")
    await eu.storno(sale, {"3308": -10_000}, day="2025-06-03")
    report = await eu.report(6)
    assert report["warnings"] == []
    assert filed(report) == [("DE", "123456789", -10_000, 0, 0)]

  async def test_an_unattributed_sale_and_its_storno_are_in_neither_figure(self, eu: EuBooks, declaration: AsyncMock) -> None:
    sale = await eu.book("2025-05-15", {"3308": 5_000}, status="reversed")
    await eu.storno(sale, {"3308": -5_000})
    report = await eu.report()
    assert (report["rows"], report["warnings"]) == ([], [])
    # Nothing is left to ask the declaration about.
    declaration.assert_not_awaited()

  async def test_a_corrected_unattributed_sale_is_one_finding_on_the_correction(self, eu: EuBooks) -> None:
    sale = await eu.book("2025-05-15", {"3308": 5_000}, status="reversed", voucher_number=10)
    await eu.storno(sale, {"3308": -5_000}, voucher_number=11)
    correction = await eu.correction(sale, {"3308": 6_000}, voucher_number=12)
    (warning,) = (await eu.report())["warnings"]
    assert (warning["code"], warning["level"], warning["journalEntryId"], warning["amount"]) == ("UNATTRIBUTED_EU_SALE", "warning", correction, 6_000)
    assert "A10, A11, A12" in warning["message"]

  async def test_a_later_storno_of_an_unattributed_sale_is_reported_negative(self, eu: EuBooks) -> None:
    sale = await eu.book("2025-05-15", {"3308": 5_000}, status="reversed")
    storno = await eu.storno(sale, {"3308": -5_000}, day="2025-06-03")
    report = await eu.report(6)
    assert report["rows"] == []
    assert [(w["code"], w["journalEntryId"], w["amount"]) for w in report["warnings"]] == [("UNATTRIBUTED_EU_SALE", storno, -5_000)]

  async def test_a_storno_of_a_linked_import_nets_it(self, eu: EuBooks) -> None:
    imported = await eu.book("2025-05-15", {"3308": 12_000}, source_type="import")
    await eu.payment(await eu.invoice(), imported)
    await eu.storno(imported, {"3308": -12_000})
    report = await eu.report()
    assert (report["rows"], codes(report)) == ([], ["ZERO_NET_EXCLUDED"])

  async def test_a_storno_of_a_sale_whose_invoice_is_gone_is_reported_too(self, eu: EuBooks) -> None:
    sale = await eu.book("2025-05-15", {"3308": 5_000}, source_type="invoice_created", source_id=GONE, status="reversed")
    await eu.storno(sale, {"3308": -5_000})
    lost = [w for w in (await eu.report())["warnings"] if w["code"] == "CUSTOMER_NOT_FOUND" and w["level"] == "error"]
    assert len(lost) == 2


@pytest.mark.asyncio
class TestSalesTheDeclarationCountsWithoutABuyer:
  async def test_a_manual_service_sale_is_a_warning_naming_the_verifikat(self, eu: EuBooks, declaration: AsyncMock) -> None:
    manual = await eu.book("2025-09-13", {"3308": "1234.56"}, voucher_number=7)
    report = await eu.report(3, "quarterly")
    assert (report["rows"], report["totals"]["grand"]) == ([], 0)
    (warning,) = report["warnings"]
    assert (warning["level"], warning["code"], warning["journalEntryId"]) == ("warning", "UNATTRIBUTED_EU_SALE", manual)
    assert warning["amount"] == Decimal("1234.56")
    message = text_like(warning["message"])
    assert "Verifikat A7 (2025-09-13)" in message
    assert "konto 3308 (ruta 39)" in message
    assert "1 234,56 kr" in message
    assert "kan vara ofullständig" in message
    assert "Om köparen har ett VAT-nummer och tjänsten beskattas i köparens land" in message
    # Asked for the quarter on the EU accounts, with the figure's own settlement accounts and from the first page.
    session, company, start, end, accounts, _, net = declaration.await_args.args
    assert (session, company, start, end) == (eu.books.session, eu.books.company_id, date(2025, 7, 1), date(2025, 9, 30))
    assert set(accounts) >= {"3308", "3108", "3107"}
    assert net == VAT_SETTLEMENT_NET_ACCOUNTS == ["2650", "1650"]
    assert declaration.await_args.kwargs == {"limit": ANY}
    declaration.assert_awaited_once()

  async def test_the_posted_bokslut_is_in_neither_figure(self, eu: EuBooks, declaration: AsyncMock) -> None:
    closing = await eu.book("2025-12-31", {"3308": -50_000}, source_type="year_end")
    await eu.books.session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :e WHERE id = :p"), {"e": closing, "p": eu.year_2025})
    report = await eu.report(4, "quarterly")
    assert (report["rows"], report["warnings"]) == ([], [])
    declaration.assert_awaited_once()

  async def test_an_unattributed_service_sale_does_not_block_the_file(self, eu: EuBooks) -> None:
    await eu.invoiced({"3308": 10_000}, day="2025-09-13")
    await eu.book("2025-09-13", {"3308": 2_500})
    report = await eu.report(3, "quarterly")
    assert filed(report) == [("DE", "123456789", 10_000, 0, 0)]
    assert report["rows"][0]["hasBlockingIssue"] is False
    assert [(w["code"], w["level"], w["amount"]) for w in report["warnings"]] == [("UNATTRIBUTED_EU_SALE", "warning", 2_500)]
    assert "DE123456789;10000;" in build_periodisk_sammanstallning_csv(report, FILER).content.decode("latin-1")

  @pytest.mark.parametrize(("account", "ruta", "bucket"), [("3108", "ruta 35", "goods"), ("3107", "ruta 38", "triangulation")])
  async def test_an_unattributed_goods_sale_blocks_the_file(self, eu: EuBooks, account: str, ruta: str, bucket: str) -> None:
    await eu.invoiced({account: 10_000}, day="2025-09-13")
    manual = await eu.book("2025-09-13", {account: 2_500})
    report = await eu.report(9)
    assert [(row["country"], row[bucket]) for row in report["rows"]] == [("DE", 10_000)]
    (warning,) = report["warnings"]
    assert (warning["level"], warning["code"], warning["journalEntryId"], warning["amount"]) == ("error", "UNATTRIBUTED_EU_SALE", manual, 2_500)
    assert f"konto {account} ({ruta})" in warning["message"]
    assert "Skatteverkets e-tjänst" in warning["message"]
    with pytest.raises(PsCsvBuildError):
      build_periodisk_sammanstallning_csv(report, FILER)

  async def test_the_declarations_lines_are_read_to_the_last_page(self, eu: EuBooks, declaration: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ps, "_SOURCE_LINES_PAGE", 2)
    await eu.invoiced({"3308": 100}, day="2025-07-01")
    second = await eu.invoiced({"3308": 200}, day="2025-07-02", voucher_number=2)
    late = await eu.book("2025-07-03", {"3308": 700})
    report = await eu.report(3, "quarterly")
    assert [(w["code"], w["journalEntryId"]) for w in report["warnings"]] == [("UNATTRIBUTED_EU_SALE", late)]
    first, last = (call.kwargs for call in declaration.await_args_list)
    assert first == {"limit": 2}
    line = await eu.books.session.scalar(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '3308'"), {"e": second})
    assert {key: str(value) for key, value in last.items()} == {
      "cursor_date": "2025-07-02",
      "cursor_voucher_number": "2",
      "cursor_entry_id": second,
      "cursor_line_id": str(line),
      "limit": "2",
    }

  async def test_a_failed_read_of_the_declaration_fails_the_report(self, eu: EuBooks, declaration: AsyncMock) -> None:
    await eu.book("2025-09-13", {"3308": 100})
    declaration.side_effect = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="boom"):
      await eu.report(3, "quarterly")


@pytest.mark.asyncio
class TestTheDeclarationsOwnMapping:
  async def test_the_companys_own_goods_account_is_filed_under_goods(self, eu: EuBooks) -> None:
    await eu.books.momskod("3058", "reverse_charge_eu_goods")
    for account in ("3058", "3308", "3108", "3107"):
      await eu.invoiced({account: 8_000 if account == "3058" else 1})
    assert filed(await eu.report()) == [("DE", "123456789", 1, 8_001, 1)]

  @pytest.mark.parametrize("treatment", ["exempt", "oss"], ids=["ruta 42", "no ruta"])
  async def test_an_eu_account_moved_to_another_ruta_is_left_out(self, eu: EuBooks, treatment: str) -> None:
    await eu.books.momskod("3308", treatment)
    for account, amount in (("3308", 8_000), ("3108", 200), ("3107", 30)):
      await eu.invoiced({account: amount})
    await eu.book("2025-05-15", {"3308": 500})
    report = await eu.report()
    assert filed(report) == [("DE", "123456789", 0, 200, 30)]
    assert report["warnings"] == []


@pytest.mark.asyncio
class TestFindUnattributedEuSales:
  async def test_names_a_corrected_bank_booked_sale_over_a_broken_year(self, eu: EuBooks, declaration: AsyncMock) -> None:
    bank = await eu.book("2026-07-20", {"3001": "1501.71"}, source_type="bank_transaction", source_id=str(uuid4()), status="reversed")
    correction = await eu.correction(bank, {"3308": "1501.71"}, day="2026-07-22", voucher_number=210)
    (warning,) = await eu.unattributed("2025-10-01", "2026-09-30")
    assert (warning["code"], warning["level"], warning["journalEntryId"]) == ("UNATTRIBUTED_EU_SALE", "warning", correction)
    assert warning["amount"] == Decimal("1501.71")
    assert "Verifikat A210 (2026-07-22)" in warning["message"]
    assert "konto 3308 (ruta 39)" in warning["message"]
    assert declaration.await_args.args[2:4] == (date(2025, 10, 1), date(2026, 9, 30))

  async def test_an_invoiced_sale_is_no_finding_and_its_customer_is_not_read(self, eu: EuBooks, declaration: AsyncMock, buyers: AsyncMock) -> None:
    await eu.invoiced({"3108": 10_000})
    assert await eu.unattributed("2025-05-01", "2025-05-31") == []
    declaration.assert_not_awaited()
    buyers.assert_not_awaited()

  async def test_an_unattributed_goods_sale_is_an_error(self, eu: EuBooks) -> None:
    manual = await eu.book("2025-05-15", {"3108": 2_500})
    found = await eu.unattributed("2025-05-01", "2025-05-31")
    assert [(w["level"], w["journalEntryId"], w["amount"]) for w in found] == [("error", manual, 2_500)]


@pytest.mark.asyncio
class TestTheReadOfThePeriodsVerifikat:
  """The TS pinned its paged read and get_entries_with_account_lines equal. The function always answers here, over the journal
  lines or, once the company is built, over its day summaries: those two are pinned instead."""

  @pytest.fixture(params=[False, True], ids=["from the lines", "from the day summaries"])
  def summaries(self, request: pytest.FixtureRequest) -> bool:
    return bool(request.param)

  async def test_asks_for_the_quarters_posted_and_reversed_verifikat_with_their_eu_lines(self, eu: EuBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(ps, "fetch_entries_with_account_lines", read)
    await eu.report(2, "quarterly")
    read.assert_awaited_once_with(
      eu.books.session,
      eu.books.company_id,
      start=date(2025, 4, 1),
      end=date(2025, 6, 30),
      accounts=ANY,
      statuses=["posted", "reversed"],
      all_lines=False,
    )
    assert set(read.await_args.kwargs["accounts"]) >= {"3308", "3108", "3107"}

  async def test_invoices_a_split_verifikat_and_a_credit_note(self, eu: EuBooks, summaries: bool) -> None:
    await eu.invoiced({"3308": 10_000})
    await eu.invoiced({"3108": 2_500, "3308": 500}, await eu.buyer("FR Customer", "FR", "FR12345678901"))
    await eu.credited({"3308": -1_000})
    if summaries:
      await rebuild_summaries(eu.books)
    assert filed(await eu.report()) == [("DE", "123456789", 9_000, 0, 0), ("FR", "12345678901", 500, 2_500, 0)]

  async def test_an_unattributed_sale_next_to_an_invoiced_one(self, eu: EuBooks, summaries: bool) -> None:
    await eu.book("2025-05-15", {"3308": "1234.56"})
    await eu.invoiced({"3308": 5_000})
    if summaries:
      await rebuild_summaries(eu.books)
    report = await eu.report(2, "quarterly")
    assert codes(report) == ["UNATTRIBUTED_EU_SALE"]
    assert filed(report) == [("DE", "123456789", 5_000, 0, 0)]

  async def test_a_reversed_sale_and_its_storno(self, eu: EuBooks, summaries: bool) -> None:
    invoice = await eu.invoice()
    sale = await eu.book("2025-05-15", {"3308": 10_000}, source_type="invoice_created", source_id=invoice, status="reversed")
    await eu.storno(sale, {"3308": -10_000}, day="2025-05-15", source_id=invoice)
    if summaries:
      await rebuild_summaries(eu.books)
    assert codes(await eu.report()) == ["ZERO_NET_EXCLUDED"]

  async def test_the_companys_own_goods_account_in_the_close_checks_findings(self, eu: EuBooks, summaries: bool) -> None:
    await eu.books.momskod("3058", "reverse_charge_eu_goods")
    manual = await eu.book("2025-05-15", {"3058": 2_500})
    if summaries:
      await rebuild_summaries(eu.books)
    found = await eu.unattributed("2025-05-01", "2025-05-31")
    assert [(w["level"], w["journalEntryId"], w["amount"]) for w in found] == [("error", manual, 2_500)]

  async def test_a_failed_read_fails_the_report(self, eu: EuBooks, monkeypatch: pytest.MonkeyPatch, links: AsyncMock) -> None:
    monkeypatch.setattr(ps, "fetch_entries_with_account_lines", AsyncMock(side_effect=RuntimeError("canceling statement due to statement timeout")))
    with pytest.raises(RuntimeError, match="statement timeout"):
      await eu.report()
    links.assert_not_awaited()
