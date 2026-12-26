"""Port of src/extensions/general/arcim-migration/lib/__tests__/customer-metadata.test.ts. The writes run against real
rows, so "only while the column is still empty" is asserted on what the card holds afterwards."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.migration_providers.customer_metadata import (
  build_customer_metadata_enrichment,
  build_supplier_enrichment,
  write_customer_enrichment,
  write_supplier_enrichment,
)
from api.models.user import User
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

METADATA = {
  "contact_person": "Anna Andersson",
  "invoice_email_cc_addresses": ["finance@example.test"],
  "invoice_email_bcc_addresses": ["archive@example.test"],
}
UNREAD: dict[str, Any] = {"contact_person": None, "invoice_email_cc_addresses": None, "invoice_email_bcc_addresses": None}
CONFIGURED: dict[str, Any] = {"contact_person": "Anna Andersson", "invoice_email_cc_addresses": [], "invoice_email_bcc_addresses": []}


class TestBuildCustomerMetadataEnrichment:
  def test_fills_metadata_that_was_never_configured(self) -> None:
    assert build_customer_metadata_enrichment(UNREAD, METADATA) == METADATA

  def test_does_not_overwrite_existing_values_or_explicit_clears(self) -> None:
    existing = {"contact_person": "", "invoice_email_cc_addresses": [], "invoice_email_bcc_addresses": ["manual@example.test"]}
    assert build_customer_metadata_enrichment(existing, METADATA) is None

  def test_fills_the_org_number_on_an_org_less_invoice_stub_and_leaves_a_set_one_alone(self) -> None:
    mapped = {"org_number": "5566778899"}
    assert build_customer_metadata_enrichment({**CONFIGURED, "org_number": None}, mapped) == mapped
    assert build_customer_metadata_enrichment({**CONFIGURED, "org_number": "5511111111"}, mapped) is None

  def test_never_gives_an_org_number_to_an_individual_matched_by_name(self) -> None:
    existing = {**CONFIGURED, "org_number": None, "customer_type": "individual"}
    assert build_customer_metadata_enrichment(existing, {"org_number": "5566778899"}) is None

  def test_fills_the_customer_number_on_a_card_that_has_none(self) -> None:
    """crm#1744; a set or cleared one is left alone, and a caller that did not read the column never fills it."""
    mapped = {"customer_number": "1001"}
    assert build_customer_metadata_enrichment({**CONFIGURED, "customer_number": None}, mapped) == mapped
    assert build_customer_metadata_enrichment({**CONFIGURED, "customer_number": "K-7"}, mapped) is None
    assert build_customer_metadata_enrichment({**CONFIGURED, "customer_number": ""}, mapped) is None
    assert build_customer_metadata_enrichment({**CONFIGURED, "customer_number": None}, {"customer_number": None}) is None
    assert build_customer_metadata_enrichment(CONFIGURED, mapped) is None

  def test_does_not_turn_unknown_provider_metadata_into_explicit_empty_values(self) -> None:
    mapped = {"contact_person": None, "invoice_email_cc_addresses": [], "invoice_email_bcc_addresses": None}
    assert build_customer_metadata_enrichment(UNREAD, mapped) is None


# A card the invoice step created: a name and nothing to reach the customer by.
STUB: dict[str, Any] = {
  **UNREAD,
  "org_number": "5566778899",
  "customer_type": "swedish_business",
  "email": None,
  "phone": None,
  "address_line1": None,
  "address_line2": None,
  "postal_code": None,
  "city": None,
  "country": "SE",
  "vat_number": None,
  "notes": None,
}
# What mapCustomer makes of the register record of the same customer.
REGISTER: dict[str, Any] = {
  "name": "Kund AB",
  "org_number": "5566778899",
  "contact_person": None,
  "email": "faktura@kund.example",
  "phone": "08-123 45 67",
  "address_line1": "Storgatan 1",
  "address_line2": None,
  "postal_code": "111 22",
  "city": "Stockholm",
  "country": "SE",
  "vat_number": "SE556677889901",
  "notes": "Ring före leverans",
  "invoice_email_cc_addresses": None,
  "invoice_email_bcc_addresses": None,
}
ADDRESS = {"address_line1": "Storgatan 1", "postal_code": "111 22", "city": "Stockholm"}


class TestAMatchedCardGetsTheDetailsANewCardWouldHaveHad:
  def test_fills_phone_email_address_vat_number_and_notes(self) -> None:
    assert build_customer_metadata_enrichment(STUB, REGISTER) == {
      "email": "faktura@kund.example",
      "phone": "08-123 45 67",
      **ADDRESS,
      "vat_number": "SE556677889901",
      "notes": "Ring före leverans",
    }

  def test_never_replaces_a_value_the_user_typed_nor_one_the_user_cleared(self) -> None:
    existing = {**STUB, "phone": "070-999 99 99", "email": "", "vat_number": "SE556677889901", "notes": "Egen anteckning"}
    assert build_customer_metadata_enrichment(existing, REGISTER) == ADDRESS

  def test_fills_the_address_only_on_a_card_with_no_part_of_one(self) -> None:
    enrichment = build_customer_metadata_enrichment({**STUB, "city": "Uppsala"}, REGISTER)
    assert enrichment is not None
    assert not {"address_line1", "city"} & enrichment.keys()

  def test_leaves_a_column_the_caller_did_not_read_alone(self) -> None:
    assert build_customer_metadata_enrichment(UNREAD, REGISTER) is None

  def test_does_not_turn_a_blank_provider_value_into_a_filled_column(self) -> None:
    blank = {**REGISTER, "phone": "  ", "email": "", "address_line1": None, "postal_code": None, "city": None, "vat_number": None, "notes": None}
    assert build_customer_metadata_enrichment(STUB, blank) is None

  def test_fills_a_supplier_the_same_way_bank_details_included(self) -> None:
    columns = "email phone address_line1 address_line2 postal_code city vat_number bankgiro plusgiro bank_account notes".split()
    stub = {**dict.fromkeys(columns), "country": "SE"}
    mapped = {
      "org_number": "5566778899",
      "email": "order@lev.example",
      "phone": "031-12 34 56",
      "address_line1": "Hamngatan 2",
      "postal_code": "411 06",
      "city": "Göteborg",
      "bankgiro": "123-4567",
    }
    row = {**mapped, "country": "SE", "plusgiro": None, "bank_account": None}
    assert build_supplier_enrichment({**stub, "org_number": None}, row) == mapped
    other = {"phone": "031-12 34 56", "bankgiro": "123-4567", "org_number": "5566778899"}
    assert build_supplier_enrichment({**stub, "phone": "031-00 00 00", "bankgiro": "765-4321"}, other) is None

  def test_fills_a_suppliers_default_account_on_a_card_that_has_none_never_over_one(self) -> None:
    proposed = {"default_expense_account": "5410"}
    assert build_supplier_enrichment({"default_expense_account": None}, proposed) == proposed
    assert build_supplier_enrichment({"default_expense_account": "6110"}, proposed) is None
    assert build_supplier_enrichment({"default_expense_account": None}, {"default_expense_account": None}) is None


CARD: dict[str, Any] = dict.fromkeys(("bankgiro", "plusgiro", "bank_account", "clearing_number", "account_number", "iban", "bic"))
ACCOUNT = {"clearing_number": "8327-9", "account_number": "123 456 789-0"}
BANK_ROW = {**ACCOUNT, "iban": "DE89370400440532013000", "bic": "COBADEFFXXX"}


class TestASuppliersBankAccount:
  def test_fills_the_clearing_and_account_number_the_iban_and_the_bic(self) -> None:
    assert build_supplier_enrichment(CARD, BANK_ROW) == BANK_ROW

  @pytest.mark.parametrize("legacy", ["123456789-0", "8327-9, 123 456 789-0"])
  def test_fills_the_account_on_the_card_an_earlier_import_gave_the_same_account(self, legacy: str) -> None:
    enrichment = build_supplier_enrichment({**CARD, "bank_account": legacy}, BANK_ROW)
    assert enrichment is not None
    assert ACCOUNT.items() <= enrichment.items()

  @pytest.mark.parametrize("own", [{"clearing_number": "6000"}, {"bank_account": "5000-1112223"}])
  def test_never_pairs_the_providers_account_with_another_on_the_card(self, own: dict[str, str]) -> None:
    enrichment = build_supplier_enrichment({**CARD, **own}, BANK_ROW)
    assert enrichment is not None
    assert "account_number" not in enrichment


class Cards:
  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID) -> None:
    self.session, self.user_id, self.company_id = session, user_id, company_id

  async def insert(self, table: str, **columns: Any) -> str:
    kind = "customer_type" if table == "customers" else "supplier_type"
    # The database's own country default is not "never configured".
    row = {
      "id": uuid4(),
      "user_id": self.user_id,
      "company_id": self.company_id,
      "name": "Kund AB",
      kind: "swedish_business",
      "country": None,
      **columns,
    }
    await self.session.execute(text(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)})"), row)
    return str(row["id"])

  async def read(self, table: str, card_id: str, *columns: str) -> tuple[Any, ...]:
    return tuple((await self.session.execute(text(f"SELECT {', '.join(columns)} FROM {table} WHERE id = :id"), {"id": card_id})).one())


@pytest_asyncio.fixture
async def cards(session: AsyncSession, user: User, company: UUID) -> Cards:
  return Cards(session, user.id, company)


@pytest.mark.asyncio
class TestWritingAnEnrichment:
  async def test_writes_only_while_every_filled_column_is_still_empty(self, cards: Cards) -> None:
    customer = await cards.insert("customers")
    changes = {"phone": "08-123 45 67", "city": "Stockholm", "invoice_email_cc_addresses": ["cc@example.test"]}
    written = await write_customer_enrichment(cards.session, str(cards.company_id), customer, changes)
    assert written.error is None
    assert str(written.rows[0]["id"]) == customer
    columns = ("phone", "city", "email", "invoice_email_cc_addresses")
    assert await cards.read("customers", customer, *columns) == ("08-123 45 67", "Stockholm", None, ["cc@example.test"])

    # A city beside a street the user typed in the meantime is not written, and neither is the phone.
    typed = await cards.insert("customers", address_line1="Egen gata 1")
    assert (await write_customer_enrichment(cards.session, str(cards.company_id), typed, changes)).rows == []
    assert await cards.read("customers", typed, "phone", "city") == (None, None)

  async def test_never_writes_another_companys_card(self, cards: Cards) -> None:
    customer = await cards.insert("customers")
    assert (await write_customer_enrichment(cards.session, str(uuid4()), customer, {"phone": "08-1"})).rows == []

  async def test_writes_a_customer_number_or_a_default_account_only_while_the_card_has_none(self, cards: Cards) -> None:
    company = str(cards.company_id)
    customer = await cards.insert("customers", address_line1="Egen gata 1")
    assert (await write_customer_enrichment(cards.session, company, customer, {"customer_number": "1001"})).rows
    assert not (await write_customer_enrichment(cards.session, company, customer, {"customer_number": "2002"})).rows
    assert await cards.read("customers", customer, "customer_number") == ("1001",)

    supplier = await cards.insert("suppliers", clearing_number="6000")
    assert (await write_supplier_enrichment(cards.session, company, supplier, {"default_expense_account": "5410"})).rows
    assert not (await write_supplier_enrichment(cards.session, company, supplier, {"default_expense_account": "6110"})).rows
    assert await cards.read("suppliers", supplier, "default_expense_account") == ("5410",)

  async def test_answers_no_row_when_the_card_got_a_value_in_between(self, cards: Cards) -> None:
    supplier = await cards.insert("suppliers", bankgiro="765-4321")
    result = await write_supplier_enrichment(cards.session, str(cards.company_id), supplier, {"phone": "031-12 34 56", "bankgiro": "123-4567"})
    assert (result.rows, result.error) == ([], None)
    assert await cards.read("suppliers", supplier, "phone", "bankgiro") == (None, "765-4321")

  async def test_writes_a_bank_account_only_while_the_card_has_neither_number(self, cards: Cards) -> None:
    company = str(cards.company_id)
    changes = {**ACCOUNT, "iban": "DE89370400440532013000"}
    empty = await cards.insert("suppliers")
    assert (await write_supplier_enrichment(cards.session, company, empty, changes)).rows
    assert await cards.read("suppliers", empty, "clearing_number", "account_number", "iban") == tuple(changes.values())

    # The account alone is refused too beside a clearing number the user typed.
    typed = await cards.insert("suppliers", clearing_number="6000")
    assert not (await write_supplier_enrichment(cards.session, company, typed, {"account_number": "123 456 789-0"})).rows
