"""Port of src/lib/providers/visma/__tests__/mapper-{invoice-currency,party,payment-status,source-voucher,supplier-rows,vat}
.test.ts (mapper-household-deduction.test.ts is in test_visma_housework.py). The field names are eAccounting's own."""

from decimal import Decimal
from typing import Any

import pytest
from api.migration_providers.visma_mapper import map_visma_to_customer, map_visma_to_sales_invoice, map_visma_to_supplier, map_visma_to_supplier_invoice

type Dto = dict[str, Any]

_SALES = {
  "Id": "s1",
  "InvoiceNumber": "10060",
  "InvoiceDate": "2026-07-24",
  "DueDate": "2026-08-10",
  "CurrencyCode": "SEK",
  "TotalAmount": 75000,
  "InvoiceCustomerName": "Kund AB",
  "Rows": [],
}
_SUPPLIER = {
  "Id": "b1",
  "InvoiceNumber": "903127919426",
  "InvoiceDate": "2026-07-31",
  "DueDate": "2026-08-30",
  "CurrencyCode": "SEK",
  "TotalAmount": 1250,
  "SupplierName": "PostNord Sverige AB",
  "Rows": [],
}


def _sales(**over: Any) -> Dto:
  return map_visma_to_sales_invoice(_SALES | over)


def _supplier(**over: Any) -> Dto:
  return map_visma_to_supplier_invoice(_SUPPLIER | over)


def _state(dto: Dto) -> tuple[str, bool, Any]:
  return dto["status"], dto["paymentStatus"]["paid"], dto["paymentStatus"]["balance"]["value"]


def _totals(dto: Dto) -> tuple[Any, Any, Any]:
  """The total, the net and the VAT of the header, None where the DTO states none."""
  totals = dto["legalMonetaryTotal"]
  return totals["payableAmount"]["value"], totals.get("lineExtensionAmount", {}).get("value"), dto.get("taxTotal", {}).get("taxAmount", {}).get("value")


class TestInvoiceCurrency:
  """CustomerInvoiceApi states each header amount in the base currency and, under *InvoiceCurrency, in the invoice's own."""

  euro = {
    "Id": "eur-1",
    "InvoiceNumber": 2001,
    "InvoiceDate": "2026-03-10",
    "CurrencyCode": "EUR",
    "CurrencyRate": 11.2,
    "TotalAmount": 112000,
    "TotalVatAmount": 22400,
    "TotalAmountInvoiceCurrency": 10000,
    "TotalVatAmountInvoiceCurrency": 2000,
    "RemainingAmount": 0,
    "RemainingAmountInvoiceCurrency": 0,
    "PaymentStatus": 0,
    "InvoiceCustomerName": "Kund AB",
    "Rows": [{"LineNumber": 1, "Text": "Konsulttjänst", "Quantity": 1, "UnitPrice": 8000, "AmountNoVat": 8000, "PercentVat": 25}],
  }

  def _euro(self, *absent: str, **over: Any) -> Dto:
    return map_visma_to_sales_invoice({key: value for key, value in (self.euro | over).items() if key not in absent})

  def test_reports_a_foreign_invoice_in_its_own_currency_not_the_base_currency_totals(self) -> None:
    dto = self._euro()
    assert dto["currencyCode"] == "EUR"
    assert dto["legalMonetaryTotal"]["payableAmount"] == {"value": 10000, "currencyCode": "EUR"}
    assert dto["legalMonetaryTotal"]["lineExtensionAmount"] == {"value": 8000, "currencyCode": "EUR"}
    assert dto["taxTotal"]["taxAmount"] == {"value": 2000, "currencyCode": "EUR"}
    assert "totalUnresolved" not in dto

  def test_leaves_the_total_of_a_foreign_invoice_without_its_own_total_unresolved(self) -> None:
    dto = self._euro("TotalAmountInvoiceCurrency")
    assert dto["totalUnresolved"] is True
    assert dto["legalMonetaryTotal"] == dict.fromkeys(("taxInclusiveAmount", "payableAmount"), {"value": 0, "currencyCode": "EUR"})
    assert "taxTotal" not in dto

  def test_agrees_with_its_own_rows(self) -> None:
    dto = self._euro()
    assert _totals(dto)[1] == sum(line["lineExtensionAmount"]["value"] for line in dto["lines"])

  def test_reads_the_open_balance_of_an_unpaid_foreign_invoice_in_the_invoice_currency(self) -> None:
    payment = self._euro(PaymentStatus=1, RemainingAmount=44800, RemainingAmountInvoiceCurrency=4000)["paymentStatus"]
    assert (payment["paid"], payment["balance"]) == (False, {"value": 4000, "currencyCode": "EUR"})

  def test_leaves_the_net_unknown_when_the_invoice_currency_vat_is_missing(self) -> None:
    assert _totals(self._euro("TotalVatAmountInvoiceCurrency")) == (10000, None, None)

  def test_reads_a_foreign_invoice_without_payment_status_as_paid_when_its_base_balance_is_0(self) -> None:
    payment = self._euro("RemainingAmountInvoiceCurrency", "PaymentStatus")["paymentStatus"]
    assert (payment["paid"], payment["balance"]) == (True, {"value": 0, "currencyCode": "EUR"})

  def test_derives_the_status_of_a_foreign_invoice_from_the_same_balance_it_reports(self) -> None:
    dto = self._euro("PaymentStatus", RemainingAmount=0, RemainingAmountInvoiceCurrency=4000)
    assert _state(dto) == ("sent", False, 4000)
    assert dto["paymentStatus"]["balance"]["currencyCode"] == "EUR"

  def test_never_takes_a_base_currency_balance_for_a_foreign_invoice(self) -> None:
    dto = self._euro("RemainingAmountInvoiceCurrency", PaymentStatus=1, RemainingAmount=44800)
    assert dto["paymentStatus"]["balance"] == {"value": 10000, "currencyCode": "EUR"}

  def test_reads_a_sek_invoice_from_the_base_family_even_when_only_some_twins_are_present(self) -> None:
    dto = _sales(TotalAmount=1250, TotalVatAmount=250, TotalAmountInvoiceCurrency=1250, RemainingAmount=500, PaymentStatus=1)
    assert (_totals(dto)[2], _state(dto)[2]) == (250, 500)

  def test_keeps_a_sek_invoice_as_it_was_with_or_without_the_twins(self) -> None:
    sek = {"TotalAmount": 1250, "TotalVatAmount": 250, "RemainingAmount": 1250, "PaymentStatus": 1}
    for twins in ({f"{key}InvoiceCurrency": value for key, value in sek.items() if key != "PaymentStatus"}, {}):
      dto = _sales(**sek, **twins)
      assert (_totals(dto), _state(dto)[2]) == ((1250, 1000, 250), 1250)
      assert "totalUnresolved" not in dto


class TestCustomer:
  customer = {
    "Id": "c0ffee00-0000-0000-0000-000000000001",
    "CustomerNumber": "1001",
    "Name": "Kunde GmbH",
    "IsPrivatePerson": False,
    "IsActive": True,
    "InvoiceAddress1": "Hauptstrasse 1",
    "InvoicePostalCode": "10115",
    "InvoiceCity": "Berlin",
    "InvoiceCountryCode": "DE",
    "EmailAddress": "rechnung@example.test",
    "EmailAddresses": ["kopia@example.test", " "],
    "Telephone": "",
    "MobilePhone": "+49 151 123",
    "ContactPersonName": "Anna Exempel",
    "VatNumber": "DE123456789",
    "TermsOfPayment": {"Id": "t-1", "Name": "20 dagar", "NumberOfDays": 20, "TermsOfPaymentTypeId": 0},
    "Note": "Fakturera i EUR",
    "ChangedUtc": "2026-10-01T10:00:00Z",
  }

  def _customer(self, **over: Any) -> Dto:
    return map_visma_to_customer(self.customer | over)

  def test_reads_the_country_from_invoice_country_code(self) -> None:
    assert self._customer()["party"]["postalAddress"] == {
      "streetName": "Hauptstrasse 1",
      "cityName": "Berlin",
      "postalZone": "10115",
      "countryCode": "DE",
    }

  def test_reads_the_vat_number_the_contact_person_the_cc_addresses_and_the_note(self) -> None:
    dto = self._customer()
    assert (dto["vatNumber"], dto["invoiceEmailCcAddresses"], dto["note"]) == ("DE123456789", ["kopia@example.test"], "Fakturera i EUR")
    contact = dto["party"]["contact"]
    assert (contact["name"], contact["email"]) == ("Anna Exempel", "rechnung@example.test")

  def test_takes_the_mobile_number_when_the_record_has_no_landline(self) -> None:
    assert self._customer()["party"]["contact"]["telephone"] == "+49 151 123"
    assert self._customer(Telephone="08-1")["party"]["contact"]["telephone"] == "08-1"

  def test_reads_normal_terms_as_days_and_leaves_the_others_to_the_default(self) -> None:
    assert self._customer()["defaultPaymentTermsDays"] == 20
    assert self._customer(TermsOfPayment={"NumberOfDays": 0, "TermsOfPaymentTypeId": 0})["defaultPaymentTermsDays"] == 0
    # CurrentMonth: 30 days from the end of the month, not 30 days net.
    assert "defaultPaymentTermsDays" not in self._customer(TermsOfPayment={"NumberOfDays": 30, "TermsOfPaymentTypeId": 1})
    assert "defaultPaymentTermsDays" not in self._customer(TermsOfPayment=None)

  def test_leaves_out_what_the_record_does_not_carry(self) -> None:
    dto = map_visma_to_customer({"Id": "c-2", "CustomerNumber": "2", "Name": "Kund", "IsActive": True})
    assert dto["party"] == {"name": "Kund", "identifications": [], "postalAddress": {}, "contact": {}}
    assert not {"vatNumber", "invoiceEmailCcAddresses", "defaultPaymentTermsDays"} & dto.keys()


class TestSupplier:
  supplier = {
    "Id": "c0ffee00-0000-0000-0000-000000000002",
    "SupplierNumber": "7",
    "Name": "Leverantör AB",
    "IsActive": True,
    "CorporateIdentityNumber": "556677-8899",
    "Address1": "Gatan 1",
    "PostalCode": "111 22",
    "City": "Stockholm",
    "CountryCode": "SE",
    "EmailAddress": "info@example.test",
    "Telephone": "08-123 45 67",
    "VatNumber": "SE556677889901",
    "BankAccountNumber": "1234-5678901",
    "BankgiroNumber": "123-4567",
    "PlusgiroNumber": "12345-6",
    "Note": "Ramavtal 2026",
    "ModifiedUtc": "2026-10-01T10:00:00Z",
  }

  def test_reads_bankgiro_and_plusgiro_under_the_names_supplier_api_gives_them(self) -> None:
    dto = map_visma_to_supplier(self.supplier)
    assert (dto["bankGiro"], dto["plusGiro"], dto["bankAccount"]) == ("123-4567", "12345-6", "1234-5678901")

  def test_reads_the_country_the_vat_number_the_phone_and_the_note(self) -> None:
    dto = map_visma_to_supplier(self.supplier)
    assert (dto["party"]["postalAddress"]["countryCode"], dto["vatNumber"], dto["note"]) == ("SE", "SE556677889901", "Ramavtal 2026")
    assert dto["party"]["contact"] == {"email": "info@example.test", "telephone": "08-123 45 67"}

  def test_reads_the_clearing_number_the_iban_the_bic_and_the_currency(self) -> None:
    bank = {"Clearing": "8327-9", "BankIban": "DE89 3704 0044 0532 0130 00", "BankBic": "COBADEFFXXX", "CurrencyCode": "EUR"}
    dto = map_visma_to_supplier(self.supplier | bank)
    assert [dto[key] for key in ("clearingNumber", "iban", "bic", "currencyCode")] == list(bank.values())
    assert not {"clearingNumber", "iban"} & map_visma_to_supplier(self.supplier | {"Clearing": " ", "BankIban": ""}).keys()


class TestSupplierInvoicePaymentStatus:
  """The /supplierinvoices list omits RemainingAmount: the PaymentStatus enum wins over a missing or zero amount."""

  def test_unpaid_3_with_remaining_amount_absent_stays_an_open_payable(self) -> None:
    assert _state(_supplier(PaymentStatus=3)) == ("booked", False, 1250)

  def test_paid_6_is_settled_even_without_remaining_amount(self) -> None:
    dto = _supplier(PaymentStatus=6, PaymentDate="2026-08-02")
    assert _state(dto) == ("paid", True, 0)
    assert dto["paymentStatus"]["lastPaymentDate"] == "2026-08-02"

  def test_paid_in_bank_9_is_settled(self) -> None:
    assert _state(_supplier(PaymentStatus=9))[1] is True

  @pytest.mark.parametrize("status", [8, 10, 11, 15, 16, 17])
  def test_bank_in_flight_states_are_not_settled(self, status: int) -> None:
    assert _state(_supplier(PaymentStatus=status))[1] is False

  def test_overdue_7_maps_to_overdue(self) -> None:
    assert _state(_supplier(PaymentStatus=7))[:2] == ("overdue", False)

  def test_unpaid_3_with_a_present_remaining_amount_of_0_stays_open_at_the_full_total(self) -> None:
    dto = _supplier(PaymentStatus=3, RemainingAmount=0)
    assert _state(dto) == ("booked", False, 1250)
    assert dto["paymentStatus"]["source"] == "enum"

  def test_overdue_7_with_remaining_amount_invoice_currency_0_is_overdue_at_the_full_total(self) -> None:
    assert _state(_supplier(PaymentStatus=7, RemainingAmountInvoiceCurrency=0)) == ("overdue", False, 1250)

  def test_paid_6_with_remaining_amount_0_is_settled(self) -> None:
    assert _state(_supplier(PaymentStatus=6, RemainingAmount=0)) == ("paid", True, 0)

  def test_labels_a_balance_derived_paid_flag_as_such_when_the_enum_is_absent(self) -> None:
    assert _supplier(RemainingAmount=0)["paymentStatus"]["source"] == "balance"
    assert _supplier()["paymentStatus"]["source"] == "balance"

  def test_partial_payment_with_remaining_amount_present_keeps_the_real_balance(self) -> None:
    assert _state(_supplier(PaymentStatus=5, RemainingAmount=250))[1:] == (False, 250)

  def test_falls_back_to_a_remaining_amount_of_0_when_the_enum_is_absent(self) -> None:
    assert _state(_supplier(RemainingAmount=0))[1] is True
    assert _state(_supplier(RemainingAmount=1250))[1] is False

  def test_both_enum_and_amount_absent_is_open_not_silently_paid(self) -> None:
    assert _state(_supplier())[1:] == (False, 1250)

  def test_is_credit_invoice_sets_invoice_type_code_381_and_status_credited(self) -> None:
    dto = _supplier(IsCreditInvoice=True, TotalAmount=-500)
    assert (dto["invoiceTypeCode"], dto["status"]) == ("381", "credited")

  def test_status_draft_0_maps_to_draft_deleted_2_to_cancelled(self) -> None:
    assert _supplier(Status=0, PaymentStatus=3)["status"] == "draft"
    assert _supplier(Status=2, PaymentStatus=3)["status"] == "cancelled"


class TestSalesInvoicePaymentStatus:
  def test_paid_0_is_settled_even_without_remaining_amount(self) -> None:
    dto = _sales(PaymentStatus=0, PaymentDate="2026-08-01")
    assert _state(dto) == ("paid", True, 0)
    assert dto["paymentStatus"]["lastPaymentDate"] == "2026-08-01"

  def test_unpaid_1_with_remaining_amount_absent_stays_open_at_full_total(self) -> None:
    assert _state(_sales(PaymentStatus=1, IsBooked=True)) == ("booked", False, 75000)

  def test_unpaid_1_with_a_present_remaining_amount_of_0_stays_open_at_the_full_total(self) -> None:
    dto = _sales(PaymentStatus=1, RemainingAmount=0, IsBooked=True)
    assert _state(dto) == ("booked", False, 75000)
    assert dto["paymentStatus"]["source"] == "enum"

  def test_overdue_2_maps_to_overdue(self) -> None:
    assert _state(_sales(PaymentStatus=2, RemainingAmount=75000))[:2] == ("overdue", False)

  def test_remaining_amount_0_with_positive_total_is_paid_when_the_enum_is_absent(self) -> None:
    assert _state(_sales(RemainingAmount=0))[:2] == ("paid", True)

  def test_a_credit_invoice_becomes_a_settled_credit_note_never_a_draft(self) -> None:
    dto = _sales(IsCreditInvoice=True, TotalAmount=-2495, RemainingAmount=0)
    assert (dto["invoiceTypeCode"], *_state(dto)[:2]) == ("381", "credited", True)

  def test_an_unbooked_unpaid_invoice_is_sent(self) -> None:
    assert _sales(PaymentStatus=1, SendType=1)["status"] == "sent"

  def test_an_unpaid_invoice_with_no_send_or_booking_flag_is_sent_never_a_draft(self) -> None:
    for over in ({"PaymentStatus": 1}, {}, {"IsSent": False, "RemainingAmount": 75000}):
      assert _sales(**over)["status"] == "sent"


class TestSourceVoucher:
  def test_parses_a_sales_voucher_number_into_series_and_number(self) -> None:
    assert _sales(VoucherNumber="A329")["sourceVoucher"] == {"series": "A", "number": 329}

  def test_keeps_a_bare_number_as_series_less(self) -> None:
    assert _sales(VoucherNumber="329")["sourceVoucher"] == {"series": None, "number": 329}

  def test_leaves_it_out_when_the_field_is_absent(self) -> None:
    assert "sourceVoucher" not in _sales()

  @pytest.mark.parametrize("number", ["", "n/a", None])
  def test_leaves_it_out_when_the_field_is_malformed(self, number: str | None) -> None:
    assert "sourceVoucher" not in _sales(VoucherNumber=number)

  def test_parses_a_supplier_voucher_number_into_series_and_number(self) -> None:
    assert _supplier(VoucherNumber="B 41")["sourceVoucher"] == {"series": "B", "number": 41}

  def test_leaves_it_out_of_a_supplier_invoice_when_absent_or_malformed(self) -> None:
    assert "sourceVoucher" not in _supplier()
    assert "sourceVoucher" not in _supplier(VoucherNumber="A")


class TestSupplierRows:
  """SupplierInvoiceApi's Rows are the registration voucher's accounting rows, each in DebetAmount or CreditAmount."""

  def _rows(self, rows: list[tuple[int, float, float]], **over: Any) -> list[tuple[str, Decimal]]:
    wire = [{"LineNumber": i, "AccountNumber": account, "DebetAmount": debit, "CreditAmount": credit} for i, (account, debit, credit) in enumerate(rows, 1)]
    dto = _supplier(**{"TotalAmount": 899, "PaymentStatus": 3, "Rows": wire, **over})
    return [(line["accountNumber"], line["lineExtensionAmount"]["value"]) for line in dto["lines"]]

  def test_states_a_debit_row_positive_and_a_credit_row_negative(self) -> None:
    rows = self._rows([(4000, 719.52, 0), (2641, 179.88, 0), (3740, 0, 0.40), (2440, 0, 899)])
    assert rows == [("4000", Decimal("719.52")), ("2641", Decimal("179.88")), ("3740", Decimal("-0.4")), ("2440", Decimal(-899))]
    assert sum(value for _, value in rows) == 0

  def test_keeps_a_kreditfaktura_reversed_the_payable_a_debit(self) -> None:
    rows = self._rows([(2440, 1250, 0), (4010, 0, 1000), (2641, 0, 250)], IsCreditInvoice=True, TotalAmount=-1250)
    assert rows == [("2440", 1250), ("4010", -1000), ("2641", -250)]
    assert _supplier(IsCreditInvoice=True, TotalAmount=-1250)["invoiceTypeCode"] == "381"

  def test_nets_a_row_that_states_both_sides_in_whole_ore(self) -> None:
    assert self._rows([(6540, 1000.1, 0.2), (2440, 0, 999.9)]) == [("6540", Decimal("999.9")), ("2440", Decimal("-999.9"))]


class TestVat:
  """TotalAmount includes VAT."""

  totals = {"TotalAmount": 106462.5, "TotalVatAmount": 21292.5}

  def test_never_reports_the_vat_inclusive_total_as_the_net(self) -> None:
    assert _totals(_sales(**self.totals)) == (Decimal("106462.5"), 85170, Decimal("21292.5"))

  def test_reads_amount_no_vat_and_percent_vat_from_the_rows(self) -> None:
    row = {"LineNumber": 1, "Text": "Konsulttjänst", "Quantity": 1, "UnitPrice": 90000, "AmountNoVat": 85170, "PercentVat": 25}
    [line] = _sales(**self.totals, Rows=[row])["lines"]
    assert (line["lineExtensionAmount"]["value"], line["taxPercent"], line["taxAmount"]["value"]) == (85170, 25, Decimal("21292.5"))

  def test_falls_back_to_unit_price_times_quantity_when_amount_no_vat_is_absent(self) -> None:
    [line] = _sales(**self.totals, Rows=[{"LineNumber": 1, "Quantity": 2, "UnitPrice": 500, "PercentVat": 25}])["lines"]
    assert (line["lineExtensionAmount"]["value"], line["taxAmount"]["value"]) == (1000, 250)

  def test_leaves_the_net_unknown_when_the_payload_states_no_vat_total(self) -> None:
    assert _totals(_sales(TotalAmount=106462.5)) == (Decimal("106462.5"), None, None)

  def test_reads_total_vat_amount_of_a_supplier_invoice(self) -> None:
    assert _totals(_supplier(TotalVatAmount=250, PaymentStatus=3)) == (1250, 1000, 250)
