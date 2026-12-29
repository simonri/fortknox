"""Port of src/lib/providers/bokio/__tests__/mapper.test.ts. The payloads have the shapes of Bokio's published company-api
spec (github.com/bokio/bokio-api)."""

from typing import Any

import pytest
from api.migration_providers.bokio_mapper import (
  bokio_unit,
  is_bokio_credit_note_payload,
  map_bokio_to_company_information,
  map_bokio_to_credit_note,
  map_bokio_to_sales_invoice,
  map_bokio_to_supplier_invoice,
)


def test_maps_the_documented_company_information_v1_fields() -> None:
  result = map_bokio_to_company_information(
    {
      "id": "9b408943-7a1e-47ac-85a7-ac52b2c210d3",
      "name": "Testbolaget AB",
      "organizationNumber": "556677-8899",
      "companyType": "limitedCompany",
      "address": {"line1": "Testgatan 1", "city": "Göteborg", "postalCode": "123 45", "country": "SE"},
    }
  )
  assert (result["companyName"], result["organizationNumber"]) == ("Testbolaget AB", "556677-8899")
  assert result["legalEntity"] == {"registrationName": "Testbolaget AB", "companyId": "556677-8899", "companyIdSchemeId": "SE:ORGNR"}
  assert result["address"] == {"streetName": "Testgatan 1", "cityName": "Göteborg", "postalZone": "123 45", "countryCode": "SE"}


def _supplier_invoice(**over: Any) -> dict[str, Any]:
  raw = {
    "id": "6f6b2f17-3c4a-4a69-9f2d-3f5d7e1b8c90",
    "invoiceNumber": "INV-001",
    "invoiceDate": "2023-10-01",
    "dueDate": "2023-10-15",
    "currency": "SEK",
    "totalAmount": 1000,
    "supplierRef": {"id": "sup-1", "name": "Leverantör AB"},
  }
  return map_bokio_to_supplier_invoice(raw | over)


class TestSupplierInvoicePaymentState:
  """The open balance (`remainingAmount`) is the only payment signal Bokio publishes on a supplier invoice."""

  def test_reads_remaining_amount_0_beside_a_real_total_as_settled(self) -> None:
    result = _supplier_invoice(remainingAmount=0)
    assert result["paymentStatus"] == {"paid": True, "balance": {"value": 0, "currencyCode": "SEK"}, "source": "balance"}
    assert result["status"] == "paid"

  def test_reads_a_partial_remaining_amount_as_an_open_balance_not_as_paid(self) -> None:
    payment = _supplier_invoice(remainingAmount=300)["paymentStatus"]
    assert (payment["paid"], payment["balance"]["value"]) == (False, 300)

  def test_leaves_the_whole_total_outstanding_when_remaining_amount_is_absent(self) -> None:
    payment = _supplier_invoice()["paymentStatus"]
    assert (payment["paid"], payment["balance"]["value"]) == (False, 1000)

  def test_does_not_call_a_0_kr_record_settled(self) -> None:
    result = _supplier_invoice(totalAmount=0, remainingAmount=0)
    assert result["paymentStatus"]["paid"] is False
    assert result["status"] != "paid"

  def test_reports_an_unpaid_invoice_bokio_has_booked_as_booked_and_one_it_has_not_as_sent(self) -> None:
    booked = _supplier_invoice(remainingAmount=1000, journalEntryRef={"id": "2d8ce6b4-1f3a-46a5-8a9d-5b7f2c4e9d10"})
    assert booked["status"] == "booked"
    assert _supplier_invoice(remainingAmount=1000, journalEntryRef=None)["status"] == "sent"


class TestSupplierInvoiceNumber:
  def test_leaves_a_missing_number_empty_instead_of_substituting_the_bokio_record_id(self) -> None:
    assert _supplier_invoice(invoiceNumber=None)["invoiceNumber"] == ""
    assert map_bokio_to_supplier_invoice({"id": "6f6b2f17", "totalAmount": 1000})["invoiceNumber"] == ""

  def test_keeps_the_supplier_number_trimmed_and_stringifies_a_numeric_one(self) -> None:
    assert _supplier_invoice(invoiceNumber="  F-77 ")["invoiceNumber"] == "F-77"
    assert _supplier_invoice(invoiceNumber=4711)["invoiceNumber"] == "4711"


def _credit_note(**over: Any) -> dict[str, Any]:
  """Shaped like `creditNoteResponseWithDiscount`: dated by creditDate, stated in magnitudes, naming the credited invoice."""
  installation = {"id": 2, "description": "Installation work", "itemType": "salesItem", "productType": "services", "unitType": "hour"}
  product = {"id": 1, "description": "Product 1", "itemType": "salesItem", "productType": "goods", "quantity": 2, "unitPrice": 100, "taxRate": 25}
  return {
    "id": "b529df79-eb7f-5ef0-a8dc-c2b71f953554",
    "status": "published",
    "invoiceNumber": "CN-2024-001",
    "invoiceRef": {"id": "a419cf69-db6f-4de9-992c-b1a60942a443", "invoiceNumber": "IN-2024-001"},
    "customerRef": {"id": "55c899c5-82b2-47fa-9c51-e35fc9b26443", "name": "customer 1", "customerNumber": "CUST-001"},
    "contactDetailRef": {"id": "d3b07384-d9a0-4c9b-8b3a-6e1f2a5c8d4e", "email": "contact@customer1.com", "phone": "+46701234567"},
    "currency": "SEK",
    "currencyRate": 1,
    "totalAmount": 6375,
    "totalTax": 1275,
    "paidAmount": 0,
    "creditDate": "2024-10-15",
    "dueDate": "2024-11-15",
    "publishedDateTime": "2024-10-15T12:00:00",
    "lineItems": [product | {"discount": {"type": "amount", "value": 100}}, installation | {"quantity": 10, "unitPrice": 500, "taxRate": 25}],
    "journalEntryRef": {"id": "340a4af0-edfd-47b1-b4ab-f30450eaac19"},
    **over,
  }


class TestCreditNote:
  def test_maps_a_published_credit_note_to_a_381_document_that_names_the_invoice_it_credits(self) -> None:
    result = map_bokio_to_credit_note(_credit_note())
    expected = {
      "id": "b529df79-eb7f-5ef0-a8dc-c2b71f953554",
      "invoiceNumber": "CN-2024-001",
      "issueDate": "2024-10-15",
      "dueDate": "2024-11-15",
      "invoiceTypeCode": "381",
      "creditedInvoiceRef": {"id": "a419cf69-db6f-4de9-992c-b1a60942a443", "invoiceNumber": "IN-2024-001"},
      "status": "credited",
      "currencyCode": "SEK",
    }
    assert {key: result[key] for key in expected} == expected
    assert result["customer"]["name"] == "customer 1"
    # Magnitudes, as Bokio states them: the importer applies the sign once.
    assert result["legalMonetaryTotal"]["payableAmount"]["value"] == 6375
    assert result["taxTotal"]["taxAmount"]["value"] == 1275
    assert result["legalMonetaryTotal"]["lineExtensionAmount"]["value"] == 5100
    assert len(result["lines"]) == 2
    line = result["lines"][1]
    assert (line["quantity"], line["unitCode"], line["taxPercent"], line["lineType"]) == (10, "tim", 25, "product")
    assert line["lineExtensionAmount"]["value"] == 5000

  def test_keeps_a_draft_credit_note_a_draft_and_copes_with_a_missing_number_and_reference(self) -> None:
    raw = _credit_note(status="draft", invoiceNumber=None, publishedDateTime=None)
    del raw["invoiceRef"]
    result = map_bokio_to_credit_note(raw)
    assert (result["status"], result["invoiceTypeCode"], result["invoiceNumber"]) == ("draft", "381", "")
    assert "creditedInvoiceRef" not in result

  def test_is_reached_through_the_sales_mapper_so_a_hydrated_detail_form_keeps_its_type_code(self) -> None:
    assert is_bokio_credit_note_payload(_credit_note())
    assert not is_bokio_credit_note_payload({"id": "x", "invoiceDate": "2024-10-01", "lineItems": []})
    assert not is_bokio_credit_note_payload(None)
    assert map_bokio_to_sales_invoice(_credit_note()) == map_bokio_to_credit_note(_credit_note())


def _sales_invoice(**over: Any) -> dict[str, Any]:
  raw = {
    "id": "a419cf69-db6f-4de9-992c-b1a60942a443",
    "invoiceNumber": "IN-2024-001",
    "invoiceDate": "2024-10-01",
    "dueDate": "2024-10-31",
    "currency": "SEK",
    "totalAmount": 1250,
    "totalTax": 250,
    "paidAmount": 0,
    "customerRef": {"id": "c-1", "name": "customer 1"},
    "lineItems": [{"id": 1, "description": "Product 1", "quantity": 1, "unitPrice": 1000, "taxRate": 25}],
  }
  return map_bokio_to_sales_invoice(raw | over)


class TestSalesInvoiceStatus:
  @pytest.mark.parametrize(
    ("bokio", "expected"),
    [
      ("draft", "draft"),
      ("published", "sent"),
      ("paid", "paid"),
      ("overPaid", "paid"),
      ("underPaid", "sent"),
      ("overdue", "overdue"),
      ("credited", "credited"),
      ("credit", "credited"),
    ],
  )
  def test_maps_bokio_status(self, bokio: str, expected: str) -> None:
    assert _sales_invoice(status=bokio)["status"] == expected

  def test_reads_an_invoice_that_has_been_credited_as_credited_not_as_a_credit_note(self) -> None:
    result = _sales_invoice(status="credited", creditNoteRefs=[{"id": "b529df79-eb7f-5ef0-a8dc-c2b71f953554"}])
    assert result["status"] == "credited"
    assert "invoiceTypeCode" not in result
    assert result["legalMonetaryTotal"]["payableAmount"]["value"] == 1250

  def test_marks_an_invoices_row_bokio_labels_credit_as_a_credit_note_without_a_credited_reference(self) -> None:
    result = _sales_invoice(status="credit")
    assert (result["invoiceTypeCode"], result["status"]) == ("381", "credited")
    assert "creditedInvoiceRef" not in result

  def test_keeps_the_open_balance_of_an_underpaid_invoice(self) -> None:
    result = _sales_invoice(status="underPaid", paidAmount=500)
    assert result["status"] == "sent"
    assert (result["paymentStatus"]["paid"], result["paymentStatus"]["balance"]["value"]) == (False, 750)


def _sale(id_: Any, description: str, unit: str, quantity: float, price: float, product_type: str = "services") -> dict[str, Any]:
  line = {"id": id_, "description": description, "itemType": "salesItem", "productType": product_type}
  return line | {"unitType": unit, "quantity": quantity, "unitPrice": price, "taxRate": 0}


def _text(id_: int, description: str) -> dict[str, Any]:
  return {"id": id_, "description": description, "itemType": "descriptionOnlyItem"}


_LINES = [
  _sale(101, "Consultancy services", "month", 0.5, 2000) | {"itemRef": {"id": "835ba700-b306-4bd9-8447-59207b6b0002", "description": "Consultancy"}},
  _sale(102, "Laptop", "piece", 1, 100, "goods"),
  _text(103, "SEK 1085 excl VAT at the ECB rate"),
  _sale(104, "Train", "unspecified", 1, 50),
  _text(105, "SEK 542.50 excl VAT at the ECB rate"),
  _sale(106, "Mileage", "mile", 2, 1.5),
]


def _invoice_with_text_rows(**over: Any) -> dict[str, Any]:
  return _sales_invoice(
    **{
      "id": "8f2c1d3e-0b4a-4c5d-9e6f-7a8b9c0d1e2f",
      "invoiceNumber": "1",
      "status": "paid",
      "currency": "EUR",
      "currencyRate": 10.85,
      "totalAmount": 1153,
      "totalTax": 0,
      "paidAmount": 1153,
      "lineItems": _LINES,
      **over,
    }
  )


def _ids(dto: dict[str, Any]) -> list[str]:
  return [line["id"] for line in dto["lines"]]


_PRINTED = ["101", "102", "103", "104", "105", "106"]
_KINDS = ["product", "product", "text", "product", "text", "product"]


class TestSalesInvoiceLines:
  def test_keeps_bokios_line_order_and_takes_the_row_kind_from_item_type(self) -> None:
    result = _invoice_with_text_rows()
    assert _ids(result) == _PRINTED
    assert [line["lineType"] for line in result["lines"]] == _KINDS
    text = result["lines"][2]
    assert text["description"] == "SEK 1085 excl VAT at the ECB rate"
    assert "quantity" not in text
    assert text["lineExtensionAmount"]["value"] == 0

  def test_maps_unit_type_to_accounted_units_and_unspecified_to_no_unit(self) -> None:
    assert [line.get("unitCode") for line in _invoice_with_text_rows()["lines"]] == ["månad", "st", None, "", None, "mil"]

  def test_turns_a_strictly_descending_id_sequence_back_into_the_printed_order(self) -> None:
    result = _invoice_with_text_rows(lineItems=_LINES[::-1])
    assert _ids(result) == _PRINTED
    assert [line["lineType"] for line in result["lines"]] == _KINDS
    # The raw payload stays as Bokio served it.
    assert [line["id"] for line in result["_raw"]["lineItems"]] == [106, 105, 104, 103, 102, 101]

  def test_turns_round_a_two_line_invoice_served_text_first(self) -> None:
    assert _ids(_invoice_with_text_rows(lineItems=[_LINES[2], _LINES[0]])) == ["101", "103"]

  def test_keeps_an_order_the_user_arranged_in_bokio_where_the_first_line_was_added_last(self) -> None:
    arranged = [_LINES[0] | {"id": 107}, *_LINES[1:]]
    assert _ids(_invoice_with_text_rows(lineItems=arranged)) == ["107", "102", "103", "104", "105", "106"]

  def test_keeps_the_served_order_when_a_line_has_no_numeric_id(self) -> None:
    lines = [_LINES[2] | {"id": "x3"}, _LINES[1] | {"id": 2}, _LINES[0] | {"id": 1}]
    assert _ids(_invoice_with_text_rows(lineItems=lines)) == ["x3", "2", "1"]

  def test_puts_a_credit_notes_lines_in_the_printed_order_too(self) -> None:
    lines = [_text(202, "Refers to invoice 1"), _sale(201, "Laptop", "piece", 1, 100)]
    assert _ids(map_bokio_to_credit_note(_credit_note(totalAmount=100, totalTax=0, lineItems=lines))) == ["201", "202"]

  def test_leaves_the_row_kind_to_inference_when_item_type_is_absent(self) -> None:
    assert "lineType" not in _sales_invoice()["lines"][0]


class TestBokioUnit:
  @pytest.mark.parametrize(
    ("unit_type", "expected"),
    [
      ("unspecified", ""),
      ("piece", "st"),
      ("hour", "tim"),
      ("day", "dag"),
      ("month", "månad"),
      ("week", "vecka"),
      ("year", "år"),
      ("minute", "min"),
      ("kilogram", "kg"),
      ("gram", "g"),
      ("ton", "ton"),
      ("liter", "l"),
      ("meter", "m"),
      ("centimeter", "cm"),
      ("millimeter", "mm"),
      ("kilometer", "km"),
      ("mile", "mil"),
      ("meterSquared", "kvm"),
      ("meterCubic", "m3"),
      ("hectar", "ha"),
      ("megabyte", "MB"),
      ("gigabyte", "GB"),
      ("words", "ord"),
    ],
  )
  def test_maps_the_enum(self, unit_type: str, expected: str) -> None:
    assert bokio_unit({"unitType": unit_type}) == expected

  def test_takes_a_custom_unit_from_custom_unit_type_trimmed_and_capped(self) -> None:
    assert bokio_unit({"unitType": "custom", "customUnitType": "  förp  "}) == "förp"
    assert bokio_unit({"unitType": "custom", "customUnitType": "x" * 40}) == "x" * 32
    assert bokio_unit({"unitType": "custom"}) == ""

  def test_says_nothing_when_the_line_states_no_unit_and_keeps_a_value_it_does_not_know(self) -> None:
    assert bokio_unit({"itemType": "descriptionOnlyItem"}) is None
    assert bokio_unit({"unitType": "lightyear"}) == "lightyear"

  def test_maps_supplier_invoice_lines_the_same_way(self) -> None:
    line = {"description": "Paper", "quantity": 1, "unitPrice": 100, "unitType": "piece", "taxRate": 25}
    assert _supplier_invoice(totalAmount=125, lineItems=[line])["lines"][0]["unitCode"] == "st"


class TestSalesInvoiceNumber:
  _ID = "cec22965-5dc1-4e13-bde6-4d51c7d7a680"

  def _draft(self, **over: Any) -> dict[str, Any]:
    return _invoice_with_text_rows(**({"id": self._ID, "invoiceNumber": None, "status": "draft", "paidAmount": 0} | over))

  def test_leaves_an_unnumbered_draft_without_a_number_instead_of_using_the_bokio_id(self) -> None:
    assert self._draft()["invoiceNumber"] == ""

  def test_leaves_an_unnumbered_cancelled_draft_without_a_number(self) -> None:
    result = self._draft(status="cancelled")
    assert (result["status"], result["invoiceNumber"]) == ("cancelled", "")

  def test_keeps_the_stated_number_trimmed_and_stringified(self) -> None:
    assert self._draft(invoiceNumber=" 1042 ")["invoiceNumber"] == "1042"
    assert self._draft(invoiceNumber=1042)["invoiceNumber"] == "1042"

  def test_keeps_the_id_on_an_issued_document_without_a_number_which_could_not_be_stored_with_none(self) -> None:
    result = self._draft(status="published")
    assert (result["status"], result["invoiceNumber"]) == ("sent", self._ID)


@pytest.mark.parametrize("ref", ["abc", 5, True, [{"id": "x", "name": "Kund AB", "invoiceNumber": "7"}]])
class TestReferenceThatIsNoObject:
  """The TS reads each through `?.[...]`, which gives undefined."""

  def test_credits_no_named_invoice(self, ref: Any) -> None:
    result = map_bokio_to_sales_invoice({"id": "cn", "creditDate": "2026-02-11", "totalAmount": 100, "invoiceRef": ref})
    assert result["invoiceTypeCode"] == "381"
    assert "creditedInvoiceRef" not in result

  def test_names_no_customer(self, ref: Any) -> None:
    assert map_bokio_to_sales_invoice({"id": "i", "totalAmount": 100, "customerRef": ref})["customer"]["name"] == ""

  def test_names_no_supplier_and_books_nothing(self, ref: Any) -> None:
    result = map_bokio_to_supplier_invoice({"id": "i", "totalAmount": 100, "supplierRef": ref, "journalEntryRef": ref})
    assert (result["supplier"]["name"], result["status"]) == ("", "sent")
