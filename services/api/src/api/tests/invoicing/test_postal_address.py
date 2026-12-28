"""Port of src/lib/invoices/__tests__/postal-address.test.ts: address order by country, "postnummer ort" in Sweden and
most of Europe, "City, ST ZIP" in the US and Canada, on the invoice PDF and wherever the app prints an address. The last
class pins the two other lines the PDF gained at the pin: Leveransadress (crm#1547) and Säte (crm#1604). Every name and
address is made up.
"""

from typing import Any

from api.invoices.delivery_address import delivery_address_lines
from api.invoices.postal_address import address_has_state, format_postal_address, postal_place_line
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_props, tree_text


def place(postal_code: str | None = None, city: str | None = None, country: str | None = None, address_state: str | None = None) -> str | None:
  return postal_place_line({"postal_code": postal_code, "city": city, "country": country, "address_state": address_state})


class TestPostalPlaceLine:
  def test_keeps_a_swedish_address_exactly_as_before(self) -> None:
    assert place("111 22", "Stockholm", "SE") == "111 22 Stockholm"
    assert place("11122", "Exempelstad", "SE") == "11122 Exempelstad"
    assert place("111 22", None, "SE") == "111 22"
    assert place(None, "Stockholm", "SE") == "Stockholm"
    assert place(None, None, "SE") is None

  def test_writes_the_rest_of_europe_the_same_way(self) -> None:
    assert place("10115", "Exempelstadt", "DE") == "10115 Exempelstadt"
    assert place("0150", "Provby", "NO") == "0150 Provby"

  def test_writes_a_us_address_city_st_zip(self) -> None:
    assert place("98006", "Bellevue", "US", "WA") == "Bellevue, WA 98006"

  def test_puts_the_city_first_in_the_us_also_without_a_state(self) -> None:
    assert place("98006", "Bellevue", "US") == "Bellevue 98006"

  def test_leaves_out_what_a_us_address_lacks(self) -> None:
    assert place(None, "Bellevue", "US", "WA") == "Bellevue, WA"
    assert place("98006", None, "US", "WA") == "WA 98006"
    assert place("98006", None, "US") == "98006"
    assert place(None, "Bellevue", "US") == "Bellevue"
    assert place("", None, "US", "  ") is None

  def test_reads_the_country_as_the_form_and_old_rows_hold_it(self) -> None:
    assert place("98006", "Bellevue", "us", "WA") == "Bellevue, WA 98006"
    assert place("98006", "Bellevue", "USA", "WA") == "Bellevue, WA 98006"

  def test_writes_a_canadian_address_city_prov_postal(self) -> None:
    assert place("K1A 0B1", "Ottawa", "CA", "ON") == "Ottawa, ON K1A 0B1"

  def test_keeps_a_state_set_elsewhere_after_the_town(self) -> None:
    assert place("2000", "Provstad", "AU", "NSW") == "2000 Provstad NSW"


class TestAddressHasState:
  def test_is_the_us_and_canada(self) -> None:
    assert [address_has_state(c) for c in ("US", "CA", "us")] == [True, True, True]
    assert [address_has_state(c) for c in ("SE", "DE", None, "")] == [False, False, False, False]


class TestFormatPostalAddress:
  def test_gives_a_swedish_block_as_before(self) -> None:
    address = {"address_line1": "Provgatan 1", "address_line2": "Box 12", "postal_code": "111 22", "city": "Stockholm", "country": "SE"}
    assert format_postal_address(address) == ["Provgatan 1", "Box 12", "111 22 Stockholm"]

  def test_gives_a_us_block_with_the_country_line_the_caller_prints(self) -> None:
    address = {"address_line1": "100 Example Ave", "postal_code": "98006", "city": "Bellevue", "address_state": "WA", "country": "US"}
    assert format_postal_address(address, "USA") == ["100 Example Ave", "Bellevue, WA 98006", "USA"]

  def test_skips_empty_parts(self) -> None:
    assert format_postal_address({"address_line1": " ", "address_line2": None, "country": "SE"}, None) == []


ITEM = {
  "id": "item-0",
  "invoice_id": "inv-1",
  "sort_order": 0,
  "line_type": "product",
  "description": "Konsulttimmar",
  "quantity": 2,
  "unit": "st",
  "unit_price": 1000,
  "line_total": 2000,
  "vat_rate": 0,
  "vat_amount": 0,
  "created_at": "2026-11-01T00:00:00Z",
}

US_CUSTOMER = make_customer(
  name="Example Corp",
  customer_type="non_eu_business",
  org_number=None,
  vat_number=None,
  address_line1="100 Example Ave",
  address_line2=None,
  postal_code="98006",
  city="Bellevue",
  address_state="WA",
  country="US",
  language="en",
)


def pdf_text(customer: dict[str, Any], delivery_address: Any = None, **company: Any) -> str:
  invoice = make_invoice(id="inv-1", status="sent", invoice_number="1001", total=2000, delivery_address=delivery_address)
  return tree_text(pdf_props(invoice, customer, [ITEM], make_company_settings(**company)))


class TestTheInvoicePdf:
  def test_prints_a_us_buyer_city_st_zip_with_the_country_on_its_own_line(self) -> None:
    text = pdf_text(US_CUSTOMER)
    assert "100 Example Ave\nBellevue, WA 98006\nUnited States" in text
    assert "98006 Bellevue" not in text

  def test_prints_a_swedish_buyer_postnummer_ort_and_no_country_as_before(self) -> None:
    buyer = make_customer(address_line1="Storgatan 1", address_line2=None, postal_code="111 22", city="Stockholm", country="SE")
    assert "Storgatan 1\n111 22 Stockholm" in pdf_text(buyer)

  def test_orders_a_delivery_address_without_its_own_country_by_the_buyers(self) -> None:
    text = pdf_text(US_CUSTOMER, {"name": "Example Warehouse", "postal_code": "98004", "city": "Bellevue"})
    assert "Example Warehouse\nBellevue 98004" in text


class TestDeliveryAddressLines:
  def test_keeps_postnummer_ort_for_a_swedish_buyer_and_follows_the_addresss_own_country_first(self) -> None:
    address = {"name": "Lager", "postal_code": "111 22", "city": "Exempelstad"}
    assert delivery_address_lines(address, "SE", lambda code: code, "SE") == ["Lager", "111 22 Exempelstad"]
    assert delivery_address_lines(address) == ["Lager", "111 22 Exempelstad"]
    us = {**address, "postal_code": "98004", "city": "Bellevue", "country": "US"}
    assert delivery_address_lines(us, "SE", lambda code: "USA", "SE") == ["Lager", "Bellevue 98004", "USA"]


class TestTheOtherLinesOfThePdf:
  def test_labels_the_delivery_address_and_prints_none_without_one(self) -> None:
    address = {"name": "Lager", "postal_code": "111 22", "city": "Exempelstad"}
    assert "Leveransadress:\nLager\n111 22 Exempelstad" in pdf_text(make_customer(language="sv"), address)
    assert "Delivery address:" in pdf_text(US_CUSTOMER, address)
    assert "Leveransadress" not in pdf_text(make_customer(language="sv"))

  def test_prints_sate_in_the_footer_for_a_legal_person_that_has_set_it(self) -> None:
    def footer(**company: Any) -> str:
      return pdf_text(make_customer(language="sv"), **company).replace("\u00a0", " ")

    assert "Säte Exempelstad" in footer(entity_type="aktiebolag", registered_office="Exempelstad")
    assert "Säte" not in footer(entity_type="aktiebolag", registered_office=None)
    assert "Säte" not in footer(entity_type="enskild_firma", registered_office="Exempelstad")
