"""What documents and doors take from a card:

- src/lib/articles/__tests__/line-name.test.ts (10 cases)
- src/lib/customers/__tests__/invoice-marking.test.ts and invoice-reference.test.ts (5 cases each)
- api.customers.record, whose upstream guard (party-readers-cover-writers.test.ts) is the MCP module's
"""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.articles.line_name import article_line_name, document_language_of, plan_article_name_swap
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.api_schemas.parties import CreateCustomerSchema, UpdateCustomerSchema
from api.customers.commands import create_customer
from api.customers.invoice_defaults import customer_invoice_marking, customer_invoice_reference, invoice_marking_for_new_invoice, your_reference_for_new_invoice
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.customers.record import CUSTOMER_RECORD_COLUMNS, CUSTOMER_RECORD_KEYS, CustomerRecordSchema, customer_record_outcome, read_customer_record
from api.models.user import User
from api.tests.parties.conftest import insert_customer
from sqlalchemy.ext.asyncio import AsyncSession

CONSULTING = {"id": "a1", "name": "Konsulttimme", "name_en": "Consulting hour"}
SWEDISH_ONLY = {"id": "a2", "name": "Fika", "name_en": None}
BLANK_ENGLISH = {"id": "a3", "name": "Resa", "name_en": "   "}
ARTICLES = [CONSULTING, SWEDISH_ONLY]


class TestDocumentLanguageOf:
  def test_is_english_only_for_a_customer_whose_language_is_en(self) -> None:
    assert [document_language_of(c) for c in ({"language": "en"}, {"language": "sv"}, {}, None)] == ["en", "sv", "sv", "sv"]


class TestArticleLineName:
  def test_takes_the_english_name_on_an_english_language_document(self) -> None:
    assert article_line_name(CONSULTING, "en") == "Consulting hour"

  def test_takes_the_swedish_name_on_a_swedish_document(self) -> None:
    assert article_line_name(CONSULTING, "sv") == "Konsulttimme"

  def test_falls_back_to_the_swedish_name_when_the_article_has_no_english_name(self) -> None:
    assert article_line_name(SWEDISH_ONLY, "en") == "Fika"
    assert article_line_name(BLANK_ENGLISH, "en") == "Resa"

  def test_trims_the_english_name(self) -> None:
    assert article_line_name({"name": "Konsulttimme", "name_en": " Consulting hour "}, "en") == "Consulting hour"


class TestPlanArticleNameSwap:
  def test_moves_an_untouched_article_line_to_the_new_language(self) -> None:
    assert plan_article_name_swap(items=[{"article_id": "a1", "description": "Konsulttimme"}], articles=ARTICLES, from_="sv", to="en") == [
      {"index": 0, "description": "Consulting hour"}
    ]
    assert plan_article_name_swap(items=[{"article_id": "a1", "description": "Consulting hour"}], articles=ARTICLES, from_="en", to="sv") == [
      {"index": 0, "description": "Konsulttimme"}
    ]

  def test_leaves_a_text_the_user_edited_a_free_text_line_and_a_text_row_alone(self) -> None:
    items = [
      {"article_id": "a1", "description": "Konsulttimme, september"},
      {"article_id": None, "description": "Konsulttimme"},
      {"line_type": "text", "article_id": "a1", "description": "Konsulttimme"},
      None,
    ]
    assert plan_article_name_swap(items=items, articles=ARTICLES, from_="sv", to="en") == []

  def test_has_nothing_to_switch_for_an_article_without_an_english_name_or_one_no_longer_in_the_list(self) -> None:
    items = [{"article_id": "a2", "description": "Fika"}, {"article_id": "gone", "description": "Konsulttimme"}]
    assert plan_article_name_swap(items=items, articles=ARTICLES, from_="sv", to="en") == []

  def test_does_nothing_when_the_language_stays_the_same(self) -> None:
    assert plan_article_name_swap(items=[{"article_id": "a1", "description": "Konsulttimme"}], articles=ARTICLES, from_="sv", to="sv") == []

  def test_keeps_the_line_index_of_each_swap(self) -> None:
    items = [{"article_id": "a2", "description": "Fika"}, {"article_id": "a1", "description": "Konsulttimme"}]
    assert plan_article_name_swap(items=items, articles=ARTICLES, from_="sv", to="en") == [{"index": 1, "description": "Consulting hour"}]


@pytest.mark.parametrize(
  ("column", "card_value", "for_new_invoice"),
  [
    ("invoice_marking", customer_invoice_marking, invoice_marking_for_new_invoice),
    ("invoice_reference", customer_invoice_reference, your_reference_for_new_invoice),
  ],
)
class TestCustomerInvoiceDefaults:
  def test_is_the_card_value_trimmed(self, column: str, card_value: Callable[..., Any], for_new_invoice: Callable[..., Any]) -> None:
    assert card_value({column: "  4500012345 "}) == "4500012345"

  def test_is_none_without_a_value(self, column: str, card_value: Callable[..., Any], for_new_invoice: Callable[..., Any]) -> None:
    assert [card_value(c) for c in (None, {}, {column: None}, {column: "   "})] == [None] * 4

  def test_keeps_what_the_caller_states(self, column: str, card_value: Callable[..., Any], for_new_invoice: Callable[..., Any]) -> None:
    assert for_new_invoice("Projekt Norr", {column: "4500012345"}) == "Projekt Norr"

  def test_takes_the_card_value_when_the_caller_states_nothing(self, column: str, card_value: Callable[..., Any], for_new_invoice: Callable[..., Any]) -> None:
    assert [for_new_invoice(stated, {column: "4500012345"}) for stated in (None, "", "   ")] == ["4500012345"] * 3

  def test_is_none_when_neither_has_one(self, column: str, card_value: Callable[..., Any], for_new_invoice: Callable[..., Any]) -> None:
    assert for_new_invoice("", {column: None}) is None
    assert for_new_invoice(None, None) is None


@pytest.mark.asyncio
class TestCustomerRecord:
  async def test_selects_the_pinned_columns_in_order(self) -> None:
    # CUSTOMER_RECORD_COLUMNS of customer-record.ts at f55bc8614, verbatim.
    assert CUSTOMER_RECORD_COLUMNS == " ".join(
      [
        "id, name, customer_type, customer_number, contact_person, email, phone, invoice_email_cc_addresses, invoice_email_bcc_addresses,",
        "address_line1, address_line2, postal_code, city, address_state, country, org_number, vat_number, vat_number_validated, personal_number,",
        "language, default_payment_terms, invoice_reference, invoice_marking, invoice_send_way, notes, party_id, archived_at, created_at, updated_at",
      ]
    )

  async def test_covers_every_field_a_customer_writer_accepts(self) -> None:
    for schema in (CreateCustomerSchema, UpdateCustomerSchema):
      assert set(schema.model_fields) <= set(CUSTOMER_RECORD_KEYS)

  async def test_reads_one_customer_masked_and_only_in_its_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(
      session,
      company,
      user.id,
      customer_type="individual",
      personal_number=encrypt_customer_personal_number("19900101-1234"),
      invoice_email_cc_addresses=["a@example.test"],
      notes="PO på varje faktura",
    )
    data, error = await read_customer_record(session, company, customer)
    assert error is None
    assert data is not None
    assert (data["personal_number"], data["notes"], data["invoice_email_cc_addresses"]) == ("********-1234", "PO på varje faktura", ["a@example.test"])
    CustomerRecordSchema.model_validate(data)
    assert await read_customer_record(session, uuid4(), customer) == (None, None)

  async def test_a_malformed_id_is_the_databases_error(self, session: AsyncSession, company: UUID) -> None:
    data, error = await read_customer_record(session, company, "nope")
    assert data is None
    assert error is not None

  async def test_cuts_a_write_outcome_to_the_record(self, session: AsyncSession, company: UUID, user: User) -> None:
    ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger())
    body = {"name": "Test AB", "customer_type": "swedish_business", "country": "SE"}
    preview = customer_record_outcome(await create_customer(ctx, body, dry_run=True))
    assert (preview.dry_run, list(preview.preview), preview.preview["id"]) == (True, list(CUSTOMER_RECORD_KEYS), None)
    created = customer_record_outcome(await create_customer(ctx, body))
    assert list(created.data) == list(CUSTOMER_RECORD_KEYS)
    CustomerRecordSchema.model_validate(created.data)

    changed = OperationOutcome(ok=True, dry_run=True, preview={"name": "Ny AB", "company_id": "c", "changes": {"name": {"from": "Test AB", "to": "Ny AB"}}})
    cut = customer_record_outcome(changed).preview
    assert ("company_id" in cut, cut["name"], cut["changes"]) == (False, "Ny AB", {"name": {"from": "Test AB", "to": "Ny AB"}})
    refused = OperationOutcome(ok=False, code="CUSTOMER_NOT_FOUND")
    assert customer_record_outcome(refused) is refused
