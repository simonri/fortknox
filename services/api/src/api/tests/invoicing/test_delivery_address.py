"""Port of the server half of src/lib/invoices/__tests__/delivery-address.test.ts (invoicing.api.23): Leveransadress per invoice
(crm#1547), validated and normalized on every write door, written only when sent, printed on the PDF. Its Peppol group (BG-13) is
test_peppol_bis_billing.py's TestRenderDelivery and the invoice editor's fields are apps/web's
src/lib/invoices/delivery-address.test.ts. Every name and address is made up."""

from typing import Any
from uuid import UUID

import pytest
from api.agent.pending.build_staged_invoice import CreateInvoiceParamsSchema
from api.agent.pending.schemas.update_invoice import UpdateInvoiceParamsSchema
from api.common.api_schemas.invoices import CreateInvoiceSchema, UpdateInvoiceSchema
from api.common.zod import parse, safe_parse, zod_output
from api.invoices.delivery_address import DELIVERY_ADDRESS_MAX_LENGTH, InvoiceDeliveryAddressSchema, delivery_address_lines, normalize_delivery_address
from api.models.user import User
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_props, tree_text
from api.tests.invoicing.test_build_invoice_write import build, ok
from sqlalchemy.ext.asyncio import AsyncSession

ADDRESS = {
  "name": "Exempelbutiken Centrum",
  "address_line1": "Provgatan 12",
  "address_line2": "Lastkaj 3",
  "postal_code": "111 22",
  "city": "Exempelstad",
  "country": "se",
}
EMPTY_FORM = dict.fromkeys(ADDRESS, "")
BODY = {
  "customer_id": "11111111-1111-4111-8111-111111111111",
  "invoice_date": "2026-10-30",
  "due_date": "2026-11-29",
  "currency": "SEK",
  "items": [{"description": "Varor", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 25}],
}


def read(schema: Any, delivery_address: Any) -> Any:
  return zod_output(parse(schema, {**BODY, "delivery_address": delivery_address}))["delivery_address"]


def accepts(schema: Any, delivery_address: Any) -> bool:
  return safe_parse(schema, {**BODY, "delivery_address": delivery_address}).success


class TestTheDeliveryAddressShape:
  def test_trims_upper_cases_the_country_and_reads_empty_parts_as_unset(self) -> None:
    assert parse(InvoiceDeliveryAddressSchema, {**ADDRESS, "name": "  Exempelbutiken Centrum ", "address_line2": ""}) == {
      "name": "Exempelbutiken Centrum",
      "address_line1": "Provgatan 12",
      "address_line2": None,
      "postal_code": "111 22",
      "city": "Exempelstad",
      "country": "SE",
    }

  def test_reads_an_address_with_nothing_in_it_as_none(self) -> None:
    assert parse(InvoiceDeliveryAddressSchema, {}) is None
    assert parse(InvoiceDeliveryAddressSchema, {"country": "DE"}) is None
    assert normalize_delivery_address("Provgatan 12") is None

  def test_refuses_an_unknown_key_and_a_country_that_is_not_an_iso_code(self) -> None:
    for change in ({"street": "x"}, {"country": "Sverige"}, {"country": "QQ"}):
      assert not safe_parse(InvoiceDeliveryAddressSchema, {**ADDRESS, **change}).success, change

  def test_is_accepted_by_the_create_edit_and_staged_schemas_null_clearing(self) -> None:
    for schema in (CreateInvoiceSchema, CreateInvoiceParamsSchema):
      created = read(schema, ADDRESS)
      assert (created["name"], created["city"], created["country"]) == ("Exempelbutiken Centrum", "Exempelstad", "SE")
    assert read(UpdateInvoiceSchema, None) is None
    for address in (normalize_delivery_address(ADDRESS), None):
      staged = parse(UpdateInvoiceParamsSchema, {"invoice_id": "11111111-1111-4111-8111-111111111111", "changes": {"delivery_address": address}})
      assert zod_output(staged)["changes"] == {"delivery_address": address}

  def test_prints_name_street_postal_line_and_a_foreign_country_only(self) -> None:
    assert delivery_address_lines(ADDRESS) == ["Exempelbutiken Centrum", "Provgatan 12", "Lastkaj 3", "111 22 Exempelstad"]
    assert "Tyskland" in delivery_address_lines({**ADDRESS, "country": "DE"}, "SE", lambda _: "Tyskland")
    assert delivery_address_lines(None) == []


class TestTheInvoiceEditorFieldsAtTheWriteDoors:
  """The bodies the editor's form sends (every part a string), through the schemas only the API has."""

  def test_saves_an_untouched_draft_with_the_address_it_had(self) -> None:
    stored = normalize_delivery_address({**ADDRESS, "address_line2": None})
    assert stored is not None
    form = {key: value or "" for key, value in stored.items()}
    assert read(CreateInvoiceSchema, form) == read(UpdateInvoiceSchema, form) == stored

  def test_clears_the_address_when_the_fields_are_emptied_and_kundens_land_stores_no_country(self) -> None:
    assert read(UpdateInvoiceSchema, EMPTY_FORM) is None
    no_country = read(UpdateInvoiceSchema, {**ADDRESS, "country": ""})
    assert (no_country["city"], no_country["country"]) == ("Exempelstad", None)

  def test_refuses_a_part_longer_than_its_field_allows(self) -> None:
    for part, limit in DELIVERY_ADDRESS_MAX_LENGTH.items():
      assert accepts(UpdateInvoiceSchema, {**ADDRESS, part: "1" * limit}), part
      assert not accepts(UpdateInvoiceSchema, {**ADDRESS, part: "1" * (limit + 1)}), part


@pytest.mark.asyncio
async def test_the_builder_writes_the_address_only_when_the_input_carries_it(session: AsyncSession, company: UUID, user: User) -> None:
  async def fields(**extra: Any) -> dict[str, Any]:
    customer = make_customer(customer_type="swedish_business")
    return ok(await build(session, company, user, customer, {**BODY, **extra})).invoice_fields

  written = (await fields(delivery_address=normalize_delivery_address(ADDRESS)))["delivery_address"]
  assert (written["name"], written["country"]) == ("Exempelbutiken Centrum", "SE")
  assert (await fields(delivery_address=None))["delivery_address"] is None
  # Omitted keeps a draft's.
  assert "delivery_address" not in await fields()


def pdf_text(delivery_address: Any, language: str = "sv") -> str:
  item = {"id": "item-0", "invoice_id": "inv-1", "sort_order": 0, "line_type": "product", "description": "Varor", "quantity": 2, "unit": "st"}
  item |= {"unit_price": 1000, "line_total": 2000, "vat_rate": 25, "vat_amount": 500, "created_at": "2026-10-15T00:00:00Z"}
  invoice = make_invoice(id="inv-1", status="sent", invoice_number="1001", total=2500, delivery_address=delivery_address)
  return tree_text(pdf_props(invoice, make_customer(language=language), [item], make_company_settings()))


class TestTheInvoicePdf:
  def test_prints_the_delivery_address_under_leveransadress(self) -> None:
    text = pdf_text(ADDRESS)
    for line in ("Leveransadress:", "Exempelbutiken Centrum", "111 22 Exempelstad"):
      assert line in text

  def test_labels_it_delivery_address_in_english_and_prints_nothing_without_one(self) -> None:
    assert "Delivery address:" in pdf_text(ADDRESS, "en")
    assert "Leveransadress" not in pdf_text(None)
