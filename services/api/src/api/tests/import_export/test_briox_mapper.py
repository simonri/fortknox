"""Port of src/lib/providers/briox/__tests__/mapper.test.ts. The status and the paid flag share one reading of "settled",
and an absent balance is never read as paid."""

from typing import Any

import pytest
from api.migration_providers.briox_mapper import (
  map_briox_to_accounting_account,
  map_briox_to_company_information,
  map_briox_to_customer,
  map_briox_to_sales_invoice,
  map_briox_to_supplier_invoice,
)

_SALES = {
  "id": 7,
  "invoice_number": "1001",
  "invoice_date": "2026-01-10",
  "due_date": "2026-02-10",
  "total_amount": 1000,
  "net_amount": 800,
  "customer_name": "Kund AB",
  "booked": True,
}


def _sales(**over: Any) -> dict[str, Any]:
  return map_briox_to_sales_invoice(_SALES | over)


def _supplier(**over: Any) -> dict[str, Any]:
  raw = {
    "id": 9,
    "invoice_number": "L-55",
    "invoice_date": "2026-01-10",
    "total_amount": 1000,
    "supplier_name": "Leverantör AB",
    "booked": True,
  }
  return map_briox_to_supplier_invoice(raw | over)


def _state(dto: dict[str, Any]) -> tuple[str, bool, Any]:
  return dto["status"], dto["paymentStatus"]["paid"], dto["paymentStatus"]["balance"]["value"]


class TestPaidStatusConsistency:
  def test_sales_absent_balance_is_not_paid(self) -> None:
    assert _state(_sales()) == ("booked", False, 1000)

  def test_sales_balance_0_with_positive_total_is_paid(self) -> None:
    assert _state(_sales(balance=0)) == ("paid", True, 0)

  def test_sales_positive_balance_is_unpaid(self) -> None:
    assert _state(_sales(balance=250)) == ("booked", False, 250)

  def test_sales_string_amounts_are_coerced(self) -> None:
    assert _state(_sales(total_amount="1000.00", balance="0.00"))[:2] == ("paid", True)
    partly_paid = _sales(total_amount="1000.00", balance="250.00")
    assert _state(partly_paid)[1:] == (False, 250)
    assert partly_paid["legalMonetaryTotal"]["taxInclusiveAmount"]["value"] == 1000

  def test_sales_fully_paid_flag_with_absent_balance_keeps_status_and_paid_consistent(self) -> None:
    assert _state(_sales(fully_paid=True)) == ("paid", True, 0)

  def test_sales_explicit_status_paid_wins_even_without_amounts(self) -> None:
    assert _state(_sales(status="paid"))[:2] == ("paid", True)

  def test_sales_zero_total_invoice_with_balance_0_is_not_marked_paid(self) -> None:
    assert _state(_sales(total_amount=0, balance=0, booked=False))[:2] == ("draft", False)

  def test_sales_cancelled_and_credited_status_outranks_settled_amounts(self) -> None:
    assert _sales(status="cancelled", balance=0)["status"] == "cancelled"
    assert _sales(status="credited", balance=0)["status"] == "credited"

  def test_sales_sent_and_overdue_statuses_derive_when_unpaid(self) -> None:
    assert _sales(booked=False, sent=True, balance=1000)["status"] == "sent"
    assert _sales(booked=False, status="overdue", balance=1000)["status"] == "overdue"

  def test_supplier_absent_balance_is_not_paid(self) -> None:
    assert _state(_supplier()) == ("booked", False, 1000)

  def test_supplier_balance_0_is_paid_with_zero_balance(self) -> None:
    assert _state(_supplier(balance=0)) == ("paid", True, 0)


class TestInvoiceNumber:
  """Briox's record id is not an invoice number."""

  def test_sales_a_numbered_invoice_keeps_its_number(self) -> None:
    dto = _sales()
    assert (dto["invoiceNumber"], dto["id"]) == ("1001", "7")

  def test_sales_an_unnumbered_draft_gets_no_number_the_briox_id_stays_the_reference(self) -> None:
    dto = _sales(booked=False, invoice_number=None)
    assert (dto["status"], dto["invoiceNumber"], dto["id"]) == ("draft", "", "7")
    assert _sales(booked=False, invoice_number="  ")["invoiceNumber"] == ""
    unnumbered = {key: value for key, value in _SALES.items() if key != "invoice_number"}
    assert map_briox_to_sales_invoice(unnumbered | {"booked": False})["invoiceNumber"] == ""

  def test_sales_an_unnumbered_cancelled_document_gets_no_number_either(self) -> None:
    dto = _sales(booked=False, invoice_number=None, status="cancelled")
    assert (dto["status"], dto["invoiceNumber"]) == ("cancelled", "")

  def test_sales_a_stated_number_is_trimmed_and_stringified(self) -> None:
    assert _sales(invoice_number=" 1042 ")["invoiceNumber"] == "1042"
    assert _sales(invoice_number=1042)["invoiceNumber"] == "1042"

  def test_sales_an_issued_invoice_without_a_number_keeps_the_id(self) -> None:
    dto = _sales(invoice_number=None)
    assert (dto["status"], dto["invoiceNumber"]) == ("booked", "7")

  def test_supplier_a_numbered_invoice_keeps_the_supplier_number(self) -> None:
    assert _supplier()["invoiceNumber"] == "L-55"

  def test_supplier_an_invoice_without_a_number_gets_none_never_the_briox_id(self) -> None:
    dto = _supplier(invoice_number=None)
    assert (dto["invoiceNumber"], dto["id"]) == ("", "9")


class TestLines:
  def test_maps_invoice_rows_to_lines_with_stringified_account_numbers(self) -> None:
    hours = {"id": 1, "description": "Konsulttimmar", "quantity": 10, "unit": "h", "price": 80, "total": 800, "vat_rate": 25}
    lines = _sales(rows=[hours | {"account_number": 3041, "article_number": "A-1"}, {"description": "Frakt", "total": 200}])["lines"]
    assert len(lines) == 2
    expected = {
      "id": "1",
      "description": "Konsulttimmar",
      "quantity": 10,
      "unitCode": "h",
      "taxPercent": 25,
      "accountNumber": "3041",
      "articleNumber": "A-1",
    }
    assert {key: lines[0][key] for key in expected} == expected
    assert lines[0]["lineExtensionAmount"]["value"] == 800
    # A row without an id falls back to its 1-based index.
    assert lines[1]["id"] == "2"
    assert "accountNumber" not in lines[1]

  def test_coerces_string_line_level_amounts(self) -> None:
    row = {"id": 1, "description": "Konsulttimmar", "quantity": "10", "price": "250.00", "total": "2500.00", "vat_rate": "25"}
    line = _sales(rows=[row])["lines"][0]
    assert (line["quantity"], line["unitPrice"]["value"], line["lineExtensionAmount"]["value"], line["taxPercent"]) == (10, 250, 2500, 25)

  def test_supplier_coerces_string_line_level_amounts_too(self) -> None:
    line = _supplier(rows=[{"id": 1, "description": "Material", "quantity": "2", "price": "125.50", "total": "251.00"}])["lines"][0]
    assert (line["quantity"], line["unitPrice"]["value"], line["lineExtensionAmount"]["value"]) == (2, 125.5, 251)


def test_maps_org_number_payment_terms_and_address() -> None:
  dto = map_briox_to_customer(
    {
      "id": 12,
      "customer_number": "K100",
      "name": "Kund AB",
      "org_number": "5560000000",
      "payment_terms_days": "30",
      "address1": "Storgatan 1",
      "zip_code": "111 22",
      "city": "Stockholm",
      "email": "kund@example.se",
      "modified_date": "2026-01-01",
    }
  )
  assert dto["customerNumber"] == "K100"
  assert dto["party"]["identifications"][0] == {"id": "5560000000", "schemeId": "SE:ORGNR"}
  assert dto["defaultPaymentTermsDays"] == 30
  assert dto["party"]["postalAddress"]["streetName"] == "Storgatan 1"
  assert dto["active"] is True


class TestAccounts:
  def test_uses_id_as_account_number_description_as_name_incoming_balance_as_opening_balance(self) -> None:
    dto = map_briox_to_accounting_account({"id": 1930, "description": "Företagskonto", "active": "1", "incoming_balance": "12500.50"})
    assert (dto["accountNumber"], dto["name"], dto["type"]) == ("1930", "Företagskonto", "asset")
    assert dto["active"] is True
    assert dto["balanceCarriedForward"] == 12500.5

  @pytest.mark.parametrize(("active", "expected"), [("0", False), ("1", True), (False, False)])
  def test_treats_active_0_as_inactive(self, active: Any, expected: bool) -> None:
    assert map_briox_to_accounting_account({"id": 3041, "description": "Försäljning", "active": active})["active"] is expected

  @pytest.mark.parametrize(("number", "expected"), [(1510, "asset"), (2440, "liability"), (3041, "revenue"), (6570, "expense")])
  def test_derives_the_account_type_from_the_bas_class(self, number: int, expected: str) -> None:
    assert map_briox_to_accounting_account({"id": number, "description": "Konto"})["type"] == expected


class TestCompanyInformation:
  def test_unwraps_the_user_info_envelope_and_reads_the_first_account(self) -> None:
    address = {"addressline1": "Storgatan 1", "zip": "111 22", "city": "Stockholm", "countrycode": "SE"}
    account = {"database_label": "Testbolaget AB", "organization_number": "5560000000", "email": "info@testbolaget.se", "address": address}
    dto = map_briox_to_company_information({"info": {"company_name": "Testbolaget AB", "accounts": [account]}})
    assert (dto["companyName"], dto["organizationNumber"]) == ("Testbolaget AB", "5560000000")
    assert dto["address"] == {"streetName": "Storgatan 1", "postalZone": "111 22", "cityName": "Stockholm", "countryCode": "SE"}
    assert dto["contact"]["email"] == "info@testbolaget.se"

  def test_falls_back_to_database_label_when_company_name_is_missing(self) -> None:
    dto = map_briox_to_company_information({"info": {"accounts": [{"database_label": "Mitt Bolag", "organization_number": "5561111111"}]}})
    assert dto["companyName"] == "Mitt Bolag"
