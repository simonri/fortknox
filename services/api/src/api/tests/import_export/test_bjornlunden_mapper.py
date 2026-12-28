"""Port of src/lib/providers/bjornlunden/__tests__/mapper.test.ts: payload shapes captured from the BL sandbox, trimmed
and anonymized. The shapes matter more than the values: `status` is an array of numeric codes, customer and supplier use
different field names for the same concepts, and a journal `amount` carries the debit/credit sign."""

from typing import Any

import pytest
from api.migration_providers.bjornlunden_mapper import (
  map_bl_to_accounting_account,
  map_bl_to_company_information,
  map_bl_to_customer,
  map_bl_to_journal,
  map_bl_to_sales_invoice,
  map_bl_to_supplier,
  map_bl_to_supplier_invoice,
)


def _sales(**over: Any) -> dict[str, Any]:
  raw = {
    "entityId": 1,
    "amount": 1250.0,
    "amountInOriginalCurrency": 1250.0,
    "amountInLocalCurrency": 1250.0,
    "amountPaidInOriginalCurrency": 0.0,
    "amountPaidInLocalCurrency": 0.0,
    "currency": "SEK",
    "customerId": "1000",
    "customerName": "Test Kund AB",
    "dueDate": "2026-03-13",
    "invoiceNumber": 1,  # BL sends a number on the customer side
    "invoiceDate": "2026-02-11",
    "ocrRef": "133",
    "paid": False,
    "preliminary": False,
    "status": [1],
  }
  return map_bl_to_sales_invoice(raw | over)


def _supplier_raw() -> dict[str, Any]:
  return {
    "entityId": 7,
    "amountInLocalCurrency": 1000.0,
    "amountPaidInLocalCurrency": 0.0,
    "amountRemainingInLocalCurrency": 1000.0,
    "currency": "SEK",
    "dueDate": "2025-12-01",
    "invoiceDate": "2025-11-01",
    "invoiceNumber": "1",  # string on the supplier side
    "paid": False,
    "preliminary": False,
    "supplierId": "1000",
    "supplierName": "Leverantör AB",
    "status": [1],
  }


class TestSalesInvoiceStatus:
  def test_unpaid_with_the_overdue_code_is_overdue(self) -> None:
    assert _sales()["status"] == "overdue"

  @pytest.mark.parametrize("status", [[0], [], None])
  def test_unpaid_without_codes_is_booked(self, status: Any) -> None:
    assert _sales(status=status)["status"] == "booked"

  def test_the_paid_flag_is_paid(self) -> None:
    dto = _sales(paid=True, amountPaidInLocalCurrency=1250.0)
    assert dto["status"] == "paid"
    assert dto["paymentStatus"] == {"paid": True, "balance": {"value": 0, "currencyCode": "SEK"}}

  @pytest.mark.parametrize("code", [2, 4])
  def test_the_fully_paid_and_overpaid_codes_are_paid_even_when_the_flag_lags(self, code: int) -> None:
    assert _sales(status=[code])["status"] == "paid"

  def test_deleted_and_customer_loss_are_terminal_and_win_over_paid(self) -> None:
    assert _sales(status=[5], paid=True)["status"] == "cancelled"
    assert _sales(status=[6])["status"] == "cancelled"

  @pytest.mark.parametrize("code", [7, 8])
  def test_the_collection_codes_are_overdue(self, code: int) -> None:
    assert _sales(status=[code])["status"] == "overdue"

  def test_preliminary_is_a_draft(self) -> None:
    assert _sales(preliminary=True, status=[0])["status"] == "draft"

  def test_maps_amounts_customer_identification_and_a_number_typed_invoice_number(self) -> None:
    dto = _sales(amountPaidInLocalCurrency=250.0)
    assert (dto["invoiceNumber"], dto["id"], dto["issueDate"], dto["dueDate"]) == ("1", "1", "2026-02-11", "2026-03-13")
    assert dto["legalMonetaryTotal"]["payableAmount"]["value"] == 1250
    assert dto["paymentStatus"]["balance"]["value"] == 1000
    assert dto["customer"] == {"name": "Test Kund AB", "identifications": [{"id": "1000", "schemeId": "BL:CUSTOMER_ID"}]}


class TestSupplierInvoice:
  def test_the_balance_comes_from_the_remaining_amount(self) -> None:
    dto = map_bl_to_supplier_invoice(_supplier_raw() | {"amountPaidInLocalCurrency": 400.0, "amountRemainingInLocalCurrency": 600.0})
    assert dto["paymentStatus"]["balance"]["value"] == 600
    assert dto["paymentStatus"]["paid"] is False

  def test_falls_back_to_total_less_paid_when_the_remaining_amount_is_absent(self) -> None:
    raw = _supplier_raw() | {"amountPaidInLocalCurrency": 400.0}
    del raw["amountRemainingInLocalCurrency"]
    assert map_bl_to_supplier_invoice(raw)["paymentStatus"]["balance"]["value"] == 600

  def test_maps_the_supplier_identification_and_the_entity_id_as_id(self) -> None:
    dto = map_bl_to_supplier_invoice(_supplier_raw())
    assert (dto["id"], dto["invoiceNumber"], dto["status"]) == ("7", "1", "overdue")
    assert dto["supplier"] == {"name": "Leverantör AB", "identifications": [{"id": "1000", "schemeId": "BL:SUPPLIER_ID"}]}

  def test_the_deleted_code_is_cancelled(self) -> None:
    assert map_bl_to_supplier_invoice(_supplier_raw() | {"status": [5]})["status"] == "cancelled"


CUSTOMER = {
  "entityId": 1,
  "id": "1000",
  "name": "test gubbe",
  "organisationNumber": "1234567890",
  "street": "",
  "box": "Chillsgatan 26A",
  "zip": "11539",
  "city": "Stockholm",
  "country": "Sverige",
  "phone": "0700000000",
  "email": "kund@example.com",
  "currency": "SEK",
  "vatNumber": "",
  "paymentTerms": "30",  # string in BL
  "closed": False,
}


class TestCustomer:
  def test_maps_id_orgnr_address_contact_and_payment_terms(self) -> None:
    dto = map_bl_to_customer(CUSTOMER)
    assert (dto["id"], dto["customerNumber"], dto["defaultPaymentTermsDays"], dto["active"]) == ("1000", "1000", 30, True)
    party = dto["party"]
    assert party["name"] == "test gubbe"
    assert party["identifications"] == [{"id": "1234567890", "schemeId": "SE:ORGNR"}]
    assert party["postalAddress"]["postalZone"] == "11539"
    assert party["postalAddress"]["additionalStreetName"] == "Chillsgatan 26A"
    assert party["contact"]["email"] == "kund@example.com"

  def test_closed_is_inactive(self) -> None:
    assert map_bl_to_customer(CUSTOMER | {"closed": True})["active"] is False


def test_supplier_maps_orgnr_address_giro_and_vat_number_from_supplier_flavored_fields() -> None:
  dto = map_bl_to_supplier(
    {
      "entityId": 1,
      "id": "1000",
      "name": "Leverantör AB",
      "organisationId": "5512345678",
      "address1": "Östermalmsgatan 26 A",
      "address2": "C/O Test",
      "zipCode": "11426",
      "city": "STOCKHOLM",
      "countryCode": "SE",
      "email": "leverantor@example.com",
      "bg": "55555555",
      "pg": None,
      "iban": None,
      "vatNr": "SE551234567801",
      "paymentTerms": "30",
      "closed": False,
    }
  )
  assert dto["id"] == "1000"
  assert dto["party"]["identifications"] == [{"id": "5512345678", "schemeId": "SE:ORGNR"}]
  address = dto["party"]["postalAddress"]
  assert (address["streetName"], address["postalZone"], address["countryCode"]) == ("Östermalmsgatan 26 A", "11426", "SE")
  assert (dto["vatNumber"], dto["bankGiro"], dto["plusGiro"], dto["defaultPaymentTermsDays"]) == ("SE551234567801", "55555555", None, 30)


class TestJournal:
  def test_a_positive_amount_is_debit_and_a_negative_one_credit(self) -> None:
    dto = map_bl_to_journal(
      {
        "entityId": 40748,
        "journalId": "B",
        "journalEntryId": 3,
        "journalEntryDate": "2025-01-08",
        "journalEntryText": "Banköverföring",
        "financialYearId": 9,
        "ledgerEntries": [{"accountId": "1930", "amount": -21600.0, "text": ""}, {"accountId": "1681", "amount": 21600.0, "text": ""}],
        "totalDebitSum": 21600.0,
        "totalCreditSum": 21600.0,
      }
    )
    assert dto["entries"] == [
      {"accountNumber": "1930", "debit": 0, "credit": 21600, "description": ""},
      {"accountNumber": "1681", "debit": 21600, "credit": 0, "description": ""},
    ]
    assert dto["totalDebit"]["value"] == dto["totalCredit"]["value"] == 21600

  def test_tolerates_empty_ledger_entries(self) -> None:
    dto = map_bl_to_journal({"entityId": 1, "journalEntryId": 206, "journalEntryDate": "2025-02-11", "ledgerEntries": []})
    assert dto["entries"] == []
    assert dto["totalDebit"]["value"] == 0


class TestAccountingAccount:
  @pytest.mark.parametrize(
    ("number", "stated", "expected"),
    [("3010", "income", "revenue"), ("8999", "cost", "expense"), ("1930", "asset", "asset"), ("2440", "liability", "liability")],
  )
  def test_prefers_bls_own_type_field(self, number: str, stated: str, expected: str) -> None:
    assert map_bl_to_accounting_account({"id": number, "name": "Konto", "type": stated})["type"] == expected

  def test_covers_off_plan_accounts_via_the_type_field_where_ranges_cannot(self) -> None:
    assert map_bl_to_accounting_account({"id": "0099", "name": "Konvertering", "type": "asset"})["type"] == "asset"

  @pytest.mark.parametrize(("number", "expected"), [("1510", "asset"), ("2610", "liability"), ("3010", "revenue"), ("6570", "expense")])
  def test_falls_back_to_bas_ranges_when_the_type_is_missing(self, number: str, expected: str) -> None:
    assert map_bl_to_accounting_account({"id": number, "name": "Konto"})["type"] == expected

  def test_maps_the_vat_code_the_sru_code_and_the_closed_flag(self) -> None:
    dto = map_bl_to_accounting_account({"id": "1930", "name": "Företagskonto", "vatCode": "0", "sruCode": "7281", "closed": True, "type": "asset"})
    assert (dto["accountNumber"], dto["vatCode"], dto["sruCode"], dto["active"]) == ("1930", "0", "7281", False)


class TestCompanyInformation:
  def test_maps_name_orgnr_and_the_preferred_currency(self) -> None:
    dto = map_bl_to_company_information(
      {
        "entityId": 1,
        "name": "Arcim TEST",
        "orgNumber": "5595386219",
        "street": "",
        "box": "Östermalmsgatan 26A",
        "zip": "114 26",
        "city": "Stockholm",
        "country": "Sverige",
        "email": "info@example.com",
        "vatNumber": "",
        "preferredSettings": {"currency": "SEK", "activeFinancialYear": "202501"},
      }
    )
    assert (dto["companyName"], dto["organizationNumber"], dto["baseCurrency"]) == ("Arcim TEST", "5595386219", "SEK")
    assert dto["address"]["postalZone"] == "114 26"
    assert dto["legalEntity"]["companyIdSchemeId"] == "SE:ORGNR"

  def test_defaults_the_currency_to_sek_when_preferred_settings_is_absent(self) -> None:
    assert map_bl_to_company_information({"name": "X"})["baseCurrency"] == "SEK"

  @pytest.mark.parametrize("settings", ["EUR", 5, [{"currency": "EUR"}]])
  def test_defaults_the_currency_to_sek_when_preferred_settings_is_no_object(self, settings: Any) -> None:
    assert map_bl_to_company_information({"name": "X", "preferredSettings": settings})["baseCurrency"] == "SEK"
