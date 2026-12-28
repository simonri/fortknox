"""Port of src/lib/providers/bokio/__tests__/mapper-party.test.ts. The field names and values are Bokio's own (`customer`
and `supplier` in its published company-api spec)."""

from typing import Any

import pytest
from api.migration_providers.bokio_mapper import map_bokio_to_customer, map_bokio_to_supplier


class TestBokioCustomer:
  def test_reads_type_private_as_a_private_customer(self) -> None:
    assert map_bokio_to_customer({"id": "c1", "name": "Anna Exempel", "type": "private", "orgNumber": "19800101-1234"})["type"] == "private"
    assert map_bokio_to_customer({"id": "c2", "name": "Kund AB", "type": "company", "orgNumber": "556677-8899"})["type"] == "company"

  def test_takes_the_default_contact_else_the_first(self) -> None:
    bo = {"name": "Bo", "email": "bo@example.test", "phone": "08-1", "isDefault": False}
    eva = {"name": "Eva", "email": "eva@example.test", "phone": "08-2", "isDefault": True}

    def contact(*details: dict[str, Any]) -> Any:
      return map_bokio_to_customer({"id": "c1", "name": "Kund AB", "type": "company", "contactsDetails": list(details)})["party"]["contact"]

    assert contact(bo, eva) == {"name": "Eva", "email": "eva@example.test", "telephone": "08-2"}
    assert contact(bo) == {"name": "Bo", "email": "bo@example.test", "telephone": "08-1"}


def _supplier(**over: Any) -> dict[str, Any]:
  return map_bokio_to_supplier(
    {
      "id": "s1",
      "name": "Leverantör AB",
      "orgNumber": "556677-8899",
      "vatNumber": "SE556677889901",
      "currency": "SEK",
      "address": {"line1": "Gatan 1", "city": "Göteborg", "postalCode": "123 45", "country": "SE"},
      **over,
    }
  )


def _payment(details: Any) -> dict[str, Any]:
  fields = ("bankGiro", "plusGiro", "clearingNumber", "bankAccount", "iban", "bic")
  return {field: value for field, value in _supplier(paymentDetails=details).items() if field in fields}


class TestBokioSupplier:
  def test_reads_the_bankgiro_from_payment_details(self) -> None:
    assert _payment({"type": "bankgiro", "bankgiroNumber": "1234-5678"}) == {"bankGiro": "1234-5678"}

  def test_reads_the_plusgiro_from_payment_details(self) -> None:
    assert _payment({"type": "plusgiro", "plusgiroNumber": "12345-6"}) == {"plusGiro": "12345-6"}

  def test_reads_a_transfer_as_the_clearing_and_account_number(self) -> None:
    transfer = {"type": "transfer", "accountNumber": "9123456"}
    assert _payment(transfer | {"clearingNumber": "8327"}) == {"clearingNumber": "8327", "bankAccount": "9123456"}
    assert _payment(transfer) == {"bankAccount": "9123456"}

  def test_reads_an_international_payment_as_the_iban_and_bic(self) -> None:
    account = {"iban": "DE89370400440532013000", "bic": "COBADEFFXXX"}
    assert _payment({"type": "internationalPayment", **account}) == account

  @pytest.mark.parametrize("over", [{}, {"paymentDetails": None}])
  def test_carries_no_payment_details_without_payment_details(self, over: dict[str, Any]) -> None:
    assert _payment(None) == {}
    assert not {"bankGiro", "plusGiro", "clearingNumber", "bankAccount", "iban", "bic"} & _supplier(**over).keys()

  @pytest.mark.parametrize("details", ["bankgiro 123", 5, True, [{"type": "bankgiro", "bankgiroNumber": "123-4567"}]])
  def test_maps_a_supplier_whose_payment_details_are_no_object_without_them(self, details: Any) -> None:
    assert _supplier(paymentDetails=details) == {**_supplier(), "_raw": {**_supplier()["_raw"], "paymentDetails": details}}

  def test_reads_the_currency_the_supplier_bills_in(self) -> None:
    assert _supplier()["currencyCode"] == "SEK"

  def test_keeps_the_identity_vat_number_and_address(self) -> None:
    dto = _supplier(paymentDetails={"type": "bankgiro", "bankgiroNumber": "1234-5678"})
    assert dto["vatNumber"] == "SE556677889901"
    assert dto["party"]["identifications"] == [{"id": "556677-8899", "schemeId": "SE:ORGNR"}]
    assert dto["party"]["postalAddress"] == {"streetName": "Gatan 1", "cityName": "Göteborg", "postalZone": "123 45", "countryCode": "SE"}
    assert "contact" not in dto["party"]
