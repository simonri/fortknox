"""Port of src/lib/providers/wint/__tests__/mapper.test.ts."""

from decimal import Decimal
from typing import Any

from api.migration_providers.company_information import map_wint_to_company_information
from api.migration_providers.wint_mapper import map_wint_to_accounting_account, map_wint_to_customer, map_wint_to_sales_invoice

type Dto = dict[str, Any]

_INVOICE = {
  "Id": 42,
  "SerialNumber": 1007,
  "Status": "Unpaid",
  "PaymentState": "Unpaid",
  "CreditStatus": "Regular",
  "PostingDate": "2026-03-01T00:00:00",
  "DueDate": "2026-03-31T00:00:00",
  "Currency": "SEK",
  "TotalAmount": 1250,
  "TotalTax": 250,
  "LeftToPay": 1250,
  "CustomerName": "Kund AB",
  "CustomerOrgNo": "556677-8899",
  "Rows": [{"Id": 1, "Description": "Konsulttimmar", "Quantity": 10, "UnitPrice": 100, "Vat": 25}],
}


def _sales(*absent: str, **over: Any) -> Dto:
  return map_wint_to_sales_invoice({key: value for key, value in (_INVOICE | over).items() if key not in absent})


def _payment(dto: Dto) -> tuple[bool, Any]:
  return dto["paymentStatus"]["paid"], dto["paymentStatus"]["balance"]["value"]


class TestSalesInvoice:
  def test_maps_identity_dates_and_amounts(self) -> None:
    dto = _sales()
    assert [dto[key] for key in ("id", "invoiceNumber", "issueDate", "dueDate", "status")] == ["42", "1007", "2026-03-01", "2026-03-31", "sent"]
    assert dto["legalMonetaryTotal"]["payableAmount"]["value"] == 1250
    assert dto["legalMonetaryTotal"]["lineExtensionAmount"]["value"] == 1000
    assert dto["taxTotal"]["taxAmount"]["value"] == 250
    assert (dto["customer"]["name"], dto["customer"]["identifications"][0]["id"]) == ("Kund AB", "556677-8899")
    assert dto["lines"][0]["lineExtensionAmount"]["value"] == 1000

  def test_derives_paid_from_status_or_payment_state_never_from_an_absent_left_to_pay(self) -> None:
    assert _sales(Status="Paid")["status"] == "paid"
    assert _payment(_sales(PaymentState="Paid"))[0] is True
    assert _payment(_sales("LeftToPay")) == (False, 1250)

  def test_maps_overdue_and_cancelled_and_credited_states(self) -> None:
    assert _sales(PaymentState="Overdue")["status"] == "overdue"
    assert _sales(Status="Collection")["status"] == "overdue"
    assert _sales(Status="Cancelled")["status"] == "cancelled"
    assert _sales(CreditStatus="Credited")["status"] == "credited"
    assert _sales(Status="NotSent")["status"] == "draft"

  def test_never_reads_a_zero_left_to_pay_as_paid_on_an_unsent_invoice(self) -> None:
    dto = _sales(Status="NotSent", LeftToPay=0)
    assert (dto["status"], *_payment(dto)) == ("draft", False, 1250)
    assert _payment(_sales(Status="NotSent", PaymentState="Paid"))[0] is True, "an explicit paid enum still wins"

  def test_forces_balance_to_0_when_paid(self) -> None:
    assert _payment(_sales(Status="Paid", LeftToPay=1250)) == (True, 0)

  def test_prefers_overridden_row_description_price_and_vat(self) -> None:
    row = {
      "Id": 1,
      "Description": "Bas",
      "OverriddenDescription": "Justerad",
      "Quantity": 2,
      "UnitPrice": 100,
      "OverriddenUnitPrice": 90,
      "Vat": 25,
      "OverriddenVat": 12,
    }
    [line] = _sales(Rows=[row])["lines"]
    assert (line["description"], line["unitPrice"]["value"], line["lineExtensionAmount"]["value"], line["taxPercent"]) == ("Justerad", 90, 180, 12)


class TestSalesInvoiceNumber:
  """WINT's record id is not an invoice number (issue #51): an unnumbered draft or cancelled invoice imports with none."""

  def test_keeps_the_serial_number_of_a_numbered_invoice(self) -> None:
    dto = _sales()
    assert (dto["invoiceNumber"], dto["id"]) == ("1007", "42")

  def test_gives_an_unsent_draft_without_a_serial_number_no_number(self) -> None:
    dto = _sales(Status="NotSent", SerialNumber=None)
    assert (dto["status"], dto["invoiceNumber"], dto["id"]) == ("draft", "", "42")
    assert _sales("SerialNumber", Status="NotSent")["invoiceNumber"] == ""

  def test_reads_the_list_forms_int64_default_0_as_no_number(self) -> None:
    assert _sales(Status="NotSent", SerialNumber=0)["invoiceNumber"] == ""

  def test_gives_a_cancelled_invoice_without_a_serial_number_no_number_either(self) -> None:
    dto = _sales(Status="Cancelled", SerialNumber=None)
    assert (dto["status"], dto["invoiceNumber"]) == ("cancelled", "")

  def test_keeps_the_id_on_an_issued_invoice_without_a_serial_number(self) -> None:
    dto = _sales(SerialNumber=None)
    assert (dto["status"], dto["invoiceNumber"]) == ("sent", "42")


class TestCustomer:
  def test_maps_identity_type_addresses_and_contact(self) -> None:
    dto = map_wint_to_customer(
      {
        "Id": 7,
        "Name": "Kund AB",
        "OrgNumber": "556677-8899",
        "Type": "Company",
        "VatNumber": "SE556677889901",
        "PaymentTerms": 30,
        "EmailAddress": "faktura@kund.se",
        "PhoneNumber": "070-1234567",
        "BillingAddress": {"Street1": "Storgatan 1", "ZipCode": "111 22", "City": "Stockholm", "CountryCode": "SE"},
        "Inactive": False,
      }
    )
    assert [dto[key] for key in ("id", "type", "active", "vatNumber", "defaultPaymentTermsDays")] == ["7", "company", True, "SE556677889901", 30]
    party = dto["party"]
    assert party["postalAddress"]["streetName"] == "Storgatan 1"
    assert party["contact"]["email"] == "faktura@kund.se"
    assert party["legalEntity"]["companyId"] == "556677-8899"

  def test_maps_private_person_and_inactive(self) -> None:
    dto = map_wint_to_customer({"Id": 8, "Name": "Anna", "Type": "PrivatePerson", "Inactive": True})
    assert (dto["type"], dto["active"]) == ("private", False)


class TestAccountingAccount:
  def test_stringifies_the_integer_account_number_and_classifies_by_range(self) -> None:
    dto = map_wint_to_accounting_account({"Id": "a1", "Name": "Företagskonto", "Number": 1930, "SRU": 7281, "Ib": 50000.505})
    assert (dto["accountNumber"], dto["type"], dto["sruCode"], dto["balanceBroughtForward"]) == ("1930", "asset", "7281", Decimal("50000.51"))

  def test_classifies_revenue_expense_equity_and_financial_income_ranges(self) -> None:
    expected = {
      3010: "revenue",
      4010: "expense",
      2440: "liability",
      2081: "equity",
      2099: "equity",
      2110: "liability",
      8310: "revenue",
      8410: "expense",
      8999: "expense",
    }
    assert {number: map_wint_to_accounting_account({"Number": number, "Name": "Konto"})["type"] for number in expected} == expected


def test_maps_the_company_information_of_api_auth() -> None:
  dto = map_wint_to_company_information(
    {
      "Id": 123,
      "Name": "Bolaget AB",
      "Org": "556699-0011",
      "Url": "https://bolaget.se",
      "FinancialYears": [{"Id": 1, "Start": "2026-01-01T00:00:00", "End": "2026-12-31T00:00:00"}],
    }
  )
  assert [dto[key] for key in ("companyName", "organizationNumber", "fiscalYearStart", "baseCurrency")] == ["Bolaget AB", "556699-0011", "2026-01-01", "SEK"]
