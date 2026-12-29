"""Ports of src/lib/providers/fortnox/__tests__/{mapper-country,mapper-customer-metadata,mapper-payment-status,mapper-phone,
mapper-source-voucher,mapper-supplier-bank,mapper-supplier-number,mapper-terms-of-payment,mapper-vat,supplier-invoice-open}
.test.ts. Every mapper against Accounted's over many payloads: tests/parity/import_export/test_parity_fortnox_mapper.py."""

from collections.abc import Callable
from decimal import Decimal
from itertools import product
from typing import Any

import pytest
from api.migration_providers.fortnox_config import FORTNOX_RESOURCE_CONFIGS
from api.migration_providers.fortnox_mapper import (
  fortnox_supplier_invoice_not_open,
  map_fortnox_to_customer,
  map_fortnox_to_sales_invoice,
  map_fortnox_to_supplier,
  map_fortnox_to_supplier_invoice,
)
from api.migration_providers.provider_dto import ResourceType

type Dto = dict[str, Any]


def _customer(**record: Any) -> Dto:
  return map_fortnox_to_customer({"CustomerNumber": "1", "Name": "Kund AB", **record})


def _supplier(**record: Any) -> Dto:
  return map_fortnox_to_supplier({"SupplierNumber": "1", "Name": "Leverantör AB", **record})


class TestCountry:
  """A customer or supplier record names its country twice; an invoice carries only the name (crm#1436)."""

  def test_reads_country_code_before_the_country_name(self) -> None:
    assert _supplier(Country="Deutschland", CountryCode="DE")["party"]["postalAddress"]["countryCode"] == "DE"

  def test_reads_country_code_when_the_record_has_no_name(self) -> None:
    assert _customer(CountryCode="NO")["party"]["postalAddress"]["countryCode"] == "NO"

  def test_falls_back_to_the_name_when_the_code_is_empty(self) -> None:
    assert _customer(Country="Sverige", CountryCode=" ")["party"]["postalAddress"]["countryCode"] == "Sverige"

  def test_keeps_the_name_on_an_invoice_which_has_no_code(self) -> None:
    dto = map_fortnox_to_sales_invoice({"DocumentNumber": "1001", "CustomerName": "Kund AS", "Country": "Norge", "InvoiceDate": "2026-09-01"})
    assert dto["customer"]["postalAddress"]["countryCode"] == "Norge"


class TestCustomerMetadata:
  def test_prefers_the_invoice_email_and_carries_the_reference_and_the_copy_recipients(self) -> None:
    dto = _customer(
      Email="general@example.test",
      EmailInvoice="invoice@example.test",
      EmailInvoiceCC="finance@example.test; owner@example.test, FINANCE@example.test",
      EmailInvoiceBCC=["archive@example.test", "audit@example.test"],
      YourReference="Anna Andersson",
      Active=True,
    )
    assert dto["party"]["contact"] == {"name": "Anna Andersson", "email": "invoice@example.test"}
    assert dto["invoiceEmailCcAddresses"] == ["finance@example.test", "owner@example.test"]
    assert dto["invoiceEmailBccAddresses"] == ["archive@example.test", "audit@example.test"]

  def test_falls_back_to_the_general_email_and_leaves_absent_copy_fields_out(self) -> None:
    dto = _customer(Email="general@example.test")
    assert dto["party"]["contact"]["email"] == "general@example.test"
    assert not {"invoiceEmailCcAddresses", "invoiceEmailBccAddresses"} & dto.keys()


class TestPhone:
  """Phone1 on a single customer or supplier, Phone in their lists (crm#1436)."""

  @pytest.mark.parametrize(
    ("make", "record", "expected"),
    [
      pytest.param(_customer, {"Phone": "08-123 45 67"}, "08-123 45 67", id="Phone from a listed customer"),
      pytest.param(_supplier, {"Phone": "070-123 45 67"}, "070-123 45 67", id="Phone from a listed supplier"),
      pytest.param(_customer, {"Phone1": "08-111", "Phone": "08-222"}, "08-111", id="Phone1 from the single record first"),
      pytest.param(_customer, {"Phone1": " ", "Phone": "08-222"}, "08-222", id="Phone when Phone1 is empty"),
      pytest.param(_customer, {"Phone1": "", "Phone2": "070-333 44 55"}, "070-333 44 55", id="Phone2 when it is the only number"),
      pytest.param(_supplier, {"Phone1": " ", "Phone2": "08-444"}, "08-444", id="Phone2 of a supplier"),
      pytest.param(_customer, {"Phone1": "08-111", "Phone2": "070-222"}, "08-111", id="Phone1 over Phone2"),
      pytest.param(_supplier, {"Phone": ""}, None, id="none"),
    ],
  )
  def test_reads_the_first_number_stated(self, make: Callable[..., Dto], record: dict[str, str], expected: str | None) -> None:
    assert make(**record)["party"]["contact"].get("telephone") == expected


class TestTermsOfPayment:
  """TermsOfPayment holds a code from the company's register; only a code that is a day count says its days."""

  @pytest.mark.parametrize("make", [_customer, _supplier])
  @pytest.mark.parametrize(("code", "days"), [("10", 10), ("30", 30), ("0", 0), (" 15 ", 15), (20, 20)])
  def test_reads_a_day_count(self, make: Callable[..., Dto], code: str | int, days: int) -> None:
    assert make(TermsOfPayment=code)["defaultPaymentTermsDays"] == days

  @pytest.mark.parametrize("make", [_customer, _supplier])
  @pytest.mark.parametrize("record", [{}, *({"TermsOfPayment": code} for code in ("K", "30D", "", None, "999", "-5", "1.5"))], ids=str)
  def test_leaves_any_other_code_unknown(self, make: Callable[..., Dto], record: dict[str, Any]) -> None:
    assert "defaultPaymentTermsDays" not in make(**record)


class TestSupplierBankDetails:
  record = {
    "ClearingNumber": "8327-9",
    "BankAccountNumber": "123 456 789-0",
    "IBAN": "DE89370400440532013000",
    "BIC": "COBADEFFXXX",
    "Currency": "EUR",
  }

  def test_reads_the_clearing_number_the_account_the_iban_the_bic_and_the_currency(self) -> None:
    expected = {"clearingNumber": "8327-9", "bankAccount": "123 456 789-0", "iban": "DE89370400440532013000", "bic": "COBADEFFXXX", "currencyCode": "EUR"}
    assert _supplier(**self.record).items() >= expected.items()

  def test_reads_an_empty_field_as_no_value(self) -> None:
    dto = _supplier(**self.record | {"ClearingNumber": "", "IBAN": " ", "BIC": "", "Currency": ""})
    assert not {"clearingNumber", "iban", "bic", "currencyCode"} & dto.keys()


def _supplier_invoice(**over: Any) -> Dto:
  raw = {
    "GivenNumber": "100",
    "Total": 1000,
    "InvoiceDate": "2026-01-10",
    "DueDate": "2026-02-10",
    "SupplierName": "Leverantör AB",
    "Booked": True,
  }
  return map_fortnox_to_supplier_invoice(raw | over)


def _sales_invoice(**over: Any) -> Dto:
  raw = {"DocumentNumber": "200", "Total": 1000, "InvoiceDate": "2026-01-10", "DueDate": "2026-02-10", "CustomerName": "Kund AB", "Sent": True}
  return map_fortnox_to_sales_invoice(raw | over)


def _state(dto: Dto) -> tuple[str, bool, Decimal]:
  return dto["status"], dto["paymentStatus"]["paid"], dto["paymentStatus"]["balance"]["value"]


class TestPaymentStatus:
  """The status and the paid flag share one reading of "settled", and an absent Balance is never read as paid."""

  def test_supplier_absent_balance_is_not_paid(self) -> None:
    assert _state(_supplier_invoice()) == ("booked", False, 1000)

  def test_supplier_balance_0_is_paid(self) -> None:
    assert _state(_supplier_invoice(Balance=0)) == ("paid", True, 0)

  def test_supplier_positive_balance_is_unpaid(self) -> None:
    assert _state(_supplier_invoice(Balance=250)) == ("booked", False, 250)

  def test_supplier_balance_is_read_from_a_string(self) -> None:
    assert _state(_supplier_invoice(Total="608.00", Balance="0.00")) == ("paid", True, 0)
    assert _state(_supplier_invoice(Total="608.00", Balance="608.00")) == ("booked", False, 608)

  def test_supplier_total_and_balance_as_strings_are_amounts(self) -> None:
    dto = _supplier_invoice(Total="1415.00", Balance="1415.00")
    amounts = [dto["legalMonetaryTotal"]["payableAmount"], dto["legalMonetaryTotal"]["taxInclusiveAmount"], dto["paymentStatus"]["balance"]]
    assert amounts == [{"value": Decimal(1415), "currencyCode": "SEK"}] * 3
    assert _state(_supplier_invoice(Total="1415.00"))[2] == 1415

  def test_supplier_fully_paid_without_a_balance_is_paid_with_nothing_outstanding(self) -> None:
    assert _state(_supplier_invoice(FullyPaid=True)) == ("paid", True, 0)

  def test_sales_absent_balance_is_not_paid(self) -> None:
    assert _state(_sales_invoice()) == ("sent", False, 1000)

  def test_sales_balance_0_is_paid(self) -> None:
    assert _state(_sales_invoice(Balance=0)) == ("paid", True, 0)

  def test_sales_fully_paid_without_a_balance_is_paid_with_nothing_outstanding(self) -> None:
    assert _state(_sales_invoice(FullyPaid=True)) == ("paid", True, 0)

  def test_sales_unsent_and_unbooked_with_balance_0_is_a_draft(self) -> None:
    assert _state(_sales_invoice(Sent=False, Booked=False, Total=0, Balance=0)) == ("draft", False, 0)

  def test_sales_unsent_and_unbooked_owes_its_whole_total_whatever_balance_says(self) -> None:
    assert _state(_sales_invoice(Sent=False, Booked=False, Total=1250, Balance=0)) == ("draft", False, 1250)

  def test_sales_unsent_and_unbooked_credit_invoice_stays_a_draft(self) -> None:
    dto = _sales_invoice(Sent=False, Booked=False, Credit="true", Total=-500, Balance=-500)
    assert dto["invoiceTypeCode"] == "381"
    assert _state(dto)[:2] == ("draft", False)

  def test_sales_cancelled_draft_stays_cancelled(self) -> None:
    assert _sales_invoice(Sent=False, Booked=False, Cancelled=True, Balance=0)["status"] == "cancelled"

  @pytest.mark.parametrize("flags", [{"Sent": False, "Booked": True}, {"Sent": True, "Booked": False}, {"Sent": None}, {"Sent": False}], ids=str)
  def test_sales_only_both_flags_stated_false_make_a_draft(self, flags: dict[str, Any]) -> None:
    assert _sales_invoice(Balance=0, **flags)["status"] == "paid"

  def test_supplier_booked_false_alone_changes_nothing(self) -> None:
    assert _state(_supplier_invoice(Booked=False, Balance=0)) == ("paid", True, 0)

  def test_paid_status_and_paid_flag_agree_and_leave_no_balance(self) -> None:
    balances: list[dict[str, Any]] = [{}, *({"Balance": balance} for balance in (0, 0.004, 250, 1000))]
    states = [_state(make(**over, **flag)) for over, flag, make in product(balances, ({}, {"FullyPaid": True}), (_supplier_invoice, _sales_invoice))]
    assert {paid for _, paid, _ in states} == {True, False}
    for status, paid, balance in states:
      assert (status == "paid") is paid
      assert balance == 0 or not paid


class TestSourceVoucher:
  """The pair the migration links an imported invoice to its SIE verifikat by (#1463)."""

  def test_sales_reads_the_series_and_the_number_and_ignores_the_year(self) -> None:
    dto = _sales_invoice(Booked=True, VoucherSeries="A", VoucherNumber=329, VoucherYear=3)
    assert dto["sourceVoucher"] == {"series": "A", "number": 329}

  def test_sales_has_none_on_the_list_form(self) -> None:
    assert "sourceVoucher" not in _sales_invoice(Booked=True)

  def test_sales_has_none_for_an_unbooked_invoice(self) -> None:
    assert "sourceVoucher" not in _sales_invoice(Booked=False, VoucherSeries="", VoucherNumber=0)

  def test_supplier_reads_the_series_and_the_number(self) -> None:
    assert _supplier_invoice(VoucherSeries="B", VoucherNumber="41", VoucherYear=3)["sourceVoucher"] == {"series": "B", "number": 41}

  def test_supplier_has_none_when_absent_or_malformed(self) -> None:
    assert "sourceVoucher" not in _supplier_invoice()
    assert "sourceVoucher" not in _supplier_invoice(VoucherSeries="B", VoucherNumber="x")

  @staticmethod
  def _reference(number: int | str, series: str, kind: str = "SUPPLIERINVOICE") -> dict[str, Any]:
    return {"Number": number, "Series": series, "Year": 10, "ReferenceType": kind}

  def test_supplier_reads_the_booking_reference_in_vouchers(self) -> None:
    dto = _supplier_invoice(Total=4680, Vouchers=[self._reference(64, "D"), self._reference(70, "E", "SUPPLIERPAYMENT")])
    assert dto["sourceVoucher"] == {"series": "D", "number": 64}

  def test_supplier_reads_a_reference_whose_number_is_a_string(self) -> None:
    assert _supplier_invoice(Vouchers=[self._reference("64", "d")])["sourceVoucher"] == {"series": "D", "number": 64}

  def test_supplier_never_guesses_between_two_booking_references(self) -> None:
    dto = _supplier_invoice(VoucherSeries="D", VoucherNumber=64, Vouchers=[self._reference(64, "D"), self._reference(65, "D")])
    assert "sourceVoucher" not in dto

  def test_supplier_has_no_booking_when_vouchers_holds_only_payments(self) -> None:
    assert "sourceVoucher" not in _supplier_invoice(Vouchers=[self._reference(70, "E", "SUPPLIERPAYMENT")])


class TestSupplierInvoiceNumber:
  """Fortnox's own GivenNumber is the record id, the number the supplier printed the invoice number (crm#1157)."""

  record = {"GivenNumber": "367", "InvoiceNumber": "21879926", "SupplierNumber": "7", "Total": 608, "VAT": 121.6, "Balance": 608, "Cancelled": False}

  def test_reads_the_suppliers_number_and_keeps_the_lopnummer_as_the_id(self) -> None:
    dto = _supplier_invoice(**self.record)
    assert (dto["id"], dto["invoiceNumber"]) == ("367", "21879926")

  def test_never_stands_the_lopnummer_in_for_a_missing_number(self) -> None:
    assert _supplier_invoice(GivenNumber="367")["invoiceNumber"] == ""
    assert [_supplier_invoice(**self.record | {"InvoiceNumber": number})["invoiceNumber"] for number in ("   ", None)] == ["", ""]

  def test_trims_the_number_and_reads_a_numeric_one_as_text(self) -> None:
    assert [_supplier_invoice(**self.record | {"InvoiceNumber": number})["invoiceNumber"] for number in (" 2026-118 ", 4711)] == ["2026-118", "4711"]

  def test_names_the_credited_invoice_by_its_lopnummer(self) -> None:
    credit = {"GivenNumber": "368", "InvoiceNumber": "K-5531", "Credit": True, "CreditReference": 367, "Total": -608, "Balance": 0}
    dto = _supplier_invoice(**self.record | credit)
    assert (dto["invoiceNumber"], dto["creditedInvoiceRef"]) == ("K-5531", {"id": "367", "invoiceNumber": "367"})


def _values(lines: list[Dto], field: str) -> list[Decimal | None]:
  return [line[field]["value"] if field in line else None for line in lines]


class TestVat:
  """GET /3/invoices answers with the short form; only GET /3/invoices/{n} carries Net, TotalVAT and InvoiceRows."""

  list_form = {
    "DocumentNumber": 4,
    "InvoiceDate": "2025-11-01",
    "DueDate": "2025-12-01",
    "CustomerName": "Ronaldiniho",
    "Currency": "SEK",
    "Total": 1845000,
    "Balance": 1845000,
    "Sent": True,
  }

  def _detail(self, *rows: dict[str, Any], **over: Any) -> Dto:
    return map_fortnox_to_sales_invoice({**self.list_form, "InvoiceRows": list(rows), **over})

  def test_the_list_form_leaves_the_net_and_the_vat_unknown(self) -> None:
    dto = map_fortnox_to_sales_invoice(self.list_form)
    assert "lineExtensionAmount" not in dto["legalMonetaryTotal"]
    assert "taxTotal" not in dto
    assert dto["legalMonetaryTotal"]["payableAmount"]["value"] == 1845000
    assert dto["lines"] == []

  def test_reads_net_and_total_vat_from_the_detail_form(self) -> None:
    row = {"RowId": 1, "Description": "Konsultarvode", "DeliveredQuantity": 1, "Price": 1476000, "Total": 1476000, "VAT": 25}
    dto = self._detail(row, Net=1476000, TotalVAT=369000)
    assert dto["legalMonetaryTotal"]["lineExtensionAmount"]["value"] == 1476000
    assert dto["taxTotal"]["taxAmount"]["value"] == 369000

  def test_derives_the_vat_of_a_row_from_its_rate(self) -> None:
    lines = self._detail({"RowId": 1, "Total": 1000000, "VAT": 25}, {"RowId": 2, "Total": 476000, "VAT": 25}, Net=1476000, TotalVAT=369000)["lines"]
    assert _values(lines, "taxAmount") == [250000, 119000]
    assert lines[0]["taxPercent"] == 25

  def test_leaves_the_vat_of_a_row_without_a_rate_unknown_and_keeps_a_stated_0(self) -> None:
    assert "taxAmount" not in self._detail({"RowId": 1, "Total": 1000})["lines"][0]
    assert self._detail({"RowId": 1, "Total": 1000, "VAT": 0})["lines"][0]["taxAmount"]["value"] == 0

  def test_supplier_net_is_unknown_without_net(self) -> None:
    assert "lineExtensionAmount" not in _supplier_invoice(Total=1250, Balance=1250)["legalMonetaryTotal"]
    detail = _supplier_invoice(Total=1250, Balance=1250, Net=1000, TotalVAT=250)
    assert detail["legalMonetaryTotal"]["lineExtensionAmount"]["value"] == 1000
    assert detail["taxTotal"]["taxAmount"]["value"] == 250


class TestVatIncludedRows:
  """An invoice priced with VAT inside: its rows once landed as if net, 956 kr with 25 % on top beside a header of
  764.80 + 191.20."""

  header = {
    "DocumentNumber": 241,
    "InvoiceDate": "2025-06-02",
    "Currency": "SEK",
    "Total": 956,
    "Balance": 0,
    "FullyPaid": True,
    "Net": 764.8,
    "TotalVAT": 191.2,
    "VATIncluded": True,
  }

  def _lines(self, *rows: dict[str, Any], **over: Any) -> list[Dto]:
    dto = map_fortnox_to_sales_invoice({**self.header, "InvoiceRows": list(rows), **over})
    assert dto["legalMonetaryTotal"]["lineExtensionAmount"]["value"] == Decimal("764.8")
    return dto["lines"]

  def test_converts_the_row_amounts_to_net_the_unit_price_included(self) -> None:
    lines = self._lines(
      {"RowId": 1, "Description": "Mugg", "DeliveredQuantity": 3, "Price": 200, "Total": 600, "VAT": 25},
      {"RowId": 2, "Description": "Frakt", "DeliveredQuantity": 1, "Price": 356, "Total": 356, "VAT": 25},
    )
    assert _values(lines, "lineExtensionAmount") == [480, Decimal("284.8")]
    assert _values(lines, "unitPrice") == [160, Decimal("284.8")]
    assert _values(lines, "taxAmount") == [120, Decimal("71.2")]

  def test_prefers_the_net_the_row_states_itself(self) -> None:
    [line] = self._lines({"RowId": 1, "Price": 956, "PriceExcludingVAT": 764.8, "Total": 956, "TotalExcludingVAT": 764.8, "VAT": 25})
    assert (line["lineExtensionAmount"]["value"], line["unitPrice"]["value"]) == (Decimal("764.8"), Decimal("764.8"))

  def test_leaves_the_rows_of_an_invoice_priced_excluding_vat_alone(self) -> None:
    [line] = self._lines({"RowId": 1, "Price": 764.8, "Total": 764.8, "VAT": 25}, VATIncluded=False)
    assert (line["lineExtensionAmount"]["value"], line["unitPrice"]["value"]) == (Decimal("764.8"), Decimal("764.8"))

  def test_keeps_the_amount_of_a_row_without_a_rate(self) -> None:
    lines = self._lines({"RowId": 1, "Description": "Referens", "Total": 0}, {"RowId": 2, "Total": 956})
    assert _values(lines, "lineExtensionAmount") == [0, 956]
    assert "taxAmount" not in lines[1]


class TestHeaderCharges:
  """Freight and the administration fee stand on the header: `Net` excludes them, `Total` and `TotalVAT` do not, and their
  VAT fields are amounts, not rates."""

  header = {
    "DocumentNumber": 295,
    "InvoiceDate": "2026-04-02",
    "Currency": "SEK",
    "Balance": 0,
    "FullyPaid": True,
    "VATIncluded": False,
    "Freight": 0,
    "FreightVAT": 0,
    "AdministrationFee": 0,
    "AdministrationFeeVAT": 0,
  }

  def _lines(self, *rows: dict[str, Any], **over: Any) -> list[Dto]:
    return map_fortnox_to_sales_invoice({**self.header, "InvoiceRows": list(rows), **over})["lines"]

  @staticmethod
  def _row(row_id: int, quantity: str, price: float, net_price: float, total: float, net: float, vat: int = 25) -> dict[str, Any]:
    amounts = {"Price": price, "PriceExcludingVAT": net_price, "Total": total, "TotalExcludingVAT": net}
    return {"RowId": row_id, "DeliveredQuantity": quantity, **amounts, "VAT": vat}

  def test_adds_a_freight_row_net_of_vat(self) -> None:
    rows = [self._row(687, "14", 359.2, 359.2, 5028.8, 5028.8), self._row(689, "12", 207.2, 207.2, 2486.4, 2486.4)]
    lines = self._lines(*rows, Total=9504, Net=7515.2, TotalVAT=1900.8, Freight=88, FreightVAT=22)
    freight = lines[-1]
    assert (freight["id"], freight["description"], freight["quantity"], freight["taxPercent"]) == ("freight", "Frakt", 1, 25)
    assert (freight["lineExtensionAmount"]["value"], freight["taxAmount"]["value"]) == (88, 22)
    assert sum(value or 0 for value in _values(lines, "lineExtensionAmount")) == Decimal("7603.2"), "9504 - 1900.80"

  def test_reads_the_freight_as_gross_on_an_invoice_priced_including_vat(self) -> None:
    rows = [self._row(544, "14", 199, 159.2, 2228.8, 1783.04), self._row(548, "0", 0, 0, 0, 0, 0)]
    lines = self._lines(*rows, VATIncluded=True, Total=2327.8, Net=1783.04, TotalVAT=465.56, Freight=99, FreightVAT=19.8)
    freight = lines[-1]
    assert (freight["lineExtensionAmount"]["value"], freight["taxAmount"]["value"], freight["taxPercent"]) == (Decimal("79.2"), Decimal("19.8"), 25)
    assert sum(value or 0 for value in _values(lines, "lineExtensionAmount")) == Decimal("1862.24"), "2327.80 - 465.56"

  def test_adds_no_row_when_the_header_carries_no_charge(self) -> None:
    assert len(self._lines(self._row(541, "1", 419, 335.2, 419, 335.2), VATIncluded=True, Total=956, Net=764.8, TotalVAT=191.2)) == 1

  def test_adds_an_administration_fee_row_the_same_way(self) -> None:
    row = {"RowId": 1, "Total": 1000, "TotalExcludingVAT": 1000, "VAT": 25}
    fee = self._lines(row, Total=1311, Net=1000, TotalVAT=262.25, AdministrationFee=49, AdministrationFeeVAT=12.25)[-1]
    assert (fee["id"], fee["description"], fee["taxPercent"]) == ("administration-fee", "Administrationsavgift", 25)
    assert (fee["lineExtensionAmount"]["value"], fee["taxAmount"]["value"]) == (49, Decimal("12.25"))

  def test_reads_the_string_quantity_as_a_number(self) -> None:
    assert self._lines({"RowId": 1, "DeliveredQuantity": "14", "Total": 1000, "VAT": 25}, Total=1250)[0]["quantity"] == 14


class TestSupplierInvoiceNotOpen:
  """Which listed invoice is an open payable is read from the list form's own fields (PH 230)."""

  item = {"GivenNumber": "1", "Total": "1250", "Balance": "1250", "Booked": True, "Cancel": False}

  @pytest.mark.parametrize(
    ("over", "expected"),
    [
      pytest.param({}, None, id="booked"),
      pytest.param({"PaymentPending": True}, None, id="in payment"),
      pytest.param({"Balance": 47993.86}, None, id="a numeric balance"),
      pytest.param({"Total": "-200", "Balance": "-200"}, None, id="an open credit"),
      pytest.param({"Balance": "0"}, "paid", id="zero as text"),
      pytest.param({"Balance": "0.00"}, "paid", id="zero with decimals"),
      pytest.param({"Balance": 0.001}, "paid", id="below an öre"),
      pytest.param({"Booked": False}, "unbooked", id="unbooked"),
      pytest.param({"Cancel": True}, "cancelled", id="the list's Cancel"),
      pytest.param({"Cancelled": True, "Balance": "0"}, "cancelled", id="the detail's Cancelled"),
      pytest.param({"Balance": ""}, None, id="an empty balance"),
    ],
  )
  def test_says_why_an_invoice_is_not_open(self, over: dict[str, Any], expected: str | None) -> None:
    assert fortnox_supplier_invoice_not_open(self.item | over) == expected

  def test_keeps_an_invoice_without_a_balance_for_the_detail_form_to_decide(self) -> None:
    assert fortnox_supplier_invoice_not_open({"GivenNumber": "1", "Booked": True}) is None


@pytest.mark.parametrize(
  ("resource_id", "query", "path"),
  [
    ("A-12", {"financialyear": "3"}, "/vouchers/A/12?financialyear=3"),
    ("A-12", None, "/vouchers/A/12"),
    ("A-1-2", {}, "/vouchers/A/1-2"),
    ("12", None, "/vouchers/12/12"),
  ],
)
def test_a_voucher_is_addressed_by_its_series_and_number(resource_id: str, query: dict[str, str] | None, path: str) -> None:
  """fortnox/config.ts resolveDetailPath, which has no TS suite of its own."""
  resolve = FORTNOX_RESOURCE_CONFIGS[ResourceType.JOURNALS].resolve_detail_path
  assert resolve is not None
  assert resolve(resource_id, query) == path
