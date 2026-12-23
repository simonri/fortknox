"""Ports of src/lib/invoices/__tests__/build-invoice-write.test.ts (32 cases), build-invoice-write-fx.test.ts (7),
build-invoice-write-gron-teknik.test.ts (8) and build-invoice-write-vat-override.test.ts (12): buildInvoiceWriteData
against the migrated database.

The TS queued the company_settings read; here it is the company's settings row. The articles lookup reads real rows
(another company's article is the one the company-scoped select cannot see), and its queued `{ error }` is a read the
database refuses. The FX cases keep the TS's point (the REAL riksbanken module, only `fetch` faked): the
exchange_rates cache is real rows, and the recorded `.eq`/`.lte` filters become the rows the builder could only have
reached through them. Real VAT, ROT/RUT and personnummer rules; the salary helpers are the conftest's owner fakes.
"""

from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common import fetch as fetch_module
from api.currency import riksbanken
from api.invoices.build_invoice_write import BuildResult, build_invoice_write_data
from api.invoices.rot_rut_rules import GRON_TEKNIK_INVOICE_ERRORS
from api.invoices.service import DEDUCTION_LINE_ERRORS
from api.invoices.vat_rules import EU_GOODS_SUPPLY_NOTICE, EXPORT_GOODS_NOTICE_SV
from api.models.user import User
from api.salary import service as salary_service
from api.tests.banking.session_sharing_world import failing_reads
from api.tests.invoicing.conftest import upsert_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_ids = iter(range(1, 10**6))


# tests/helpers.ts makeCustomer
def make_customer(**overrides: Any) -> dict[str, Any]:
  return {
    "id": f"test-{next(_ids)}",
    "user_id": "user-1",
    "company_id": "company-1",
    "name": "Test AB",
    "customer_type": "swedish_business",
    "customer_number": None,
    "email": "kontakt@test.se",
    "phone": None,
    "address_line1": "Storgatan 1",
    "address_line2": None,
    "postal_code": "111 22",
    "city": "Stockholm",
    "country": "SE",
    "org_number": "5566778899",
    "vat_number": "SE556677889901",
    "vat_number_validated": True,
    "vat_number_validated_at": "2024-01-01T00:00:00Z",
    "personal_number": None,
    "contact_person": None,
    "invoice_email_cc_addresses": None,
    "invoice_email_bcc_addresses": None,
    "language": "sv",
    "default_payment_terms": 30,
    "notes": None,
    "created_at": "2024-01-01T00:00:00Z",
    "updated_at": "2024-01-01T00:00:00Z",
    **overrides,
  }


BASE_HEADER: dict[str, Any] = {"customer_id": "customer-1", "invoice_date": "2026-06-15", "due_date": "2026-07-15", "currency": "SEK"}


def line(description: str, quantity: float, unit: str, unit_price: float, vat_rate: float | None = None, **extra: Any) -> dict[str, Any]:
  item: dict[str, Any] = {"description": description, "quantity": quantity, "unit": unit, "unit_price": unit_price}
  if vat_rate is not None:
    item["vat_rate"] = vat_rate
  return {**item, **extra}


async def build(
  session: AsyncSession,
  company: UUID,
  user: User,
  customer: dict[str, Any],
  input_: dict[str, Any],
  document_type: str = "invoice",
  *,
  vat_registered: bool = True,
  existing_personnummer: dict[str, Any] | None = None,
  existing_vat_override: dict[str, Any] | None = None,
) -> BuildResult:
  await upsert_settings(session, company, user.id, vat_registered=vat_registered)
  return await build_invoice_write_data(
    session,
    company_id=company,
    customer=customer,
    document_type=document_type,
    input_=input_,
    existing_personnummer=existing_personnummer,
    existing_vat_override=existing_vat_override,
  )


def ok(result: BuildResult) -> BuildResult:
  assert result.ok, (result.code, result.details, result.db_error)
  return result


def matches(actual: dict[str, Any], expected: dict[str, Any]) -> None:
  assert {k: actual.get(k, "<absent>") for k in expected} == expected


DE_VALIDATED = {"customer_type": "eu_business", "country": "DE", "vat_number": "DE811234567", "vat_number_validated": True}


# ── build-invoice-write.test.ts ─────────────────────────────────────────────────────────────────────────────────────


class TestBuildInvoiceWriteData:
  async def test_computes_totals_and_item_rows_for_a_domestic_25_invoice_and_omits_number_status(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [line("Konsult", 10, "tim", 1000, 25)]}))
    fields = result.invoice_fields
    assert (fields["subtotal"], fields["vat_amount"], fields["total"], fields["remaining_amount"], fields["vat_rate"]) == (10000, 2500, 12500, 12500, 25)
    for owned in ("invoice_number", "status", "user_id"):
      assert owned not in fields
    assert len(result.items) == 1
    assert "invoice_id" not in result.items[0]
    matches(result.items[0], {"sort_order": 0, "line_type": "product", "line_total": 10000, "vat_rate": 25, "vat_amount": 2500})

  async def test_maps_payment_link_url_to_a_concrete_trimmed_value_null_when_absent(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer()
    with_link = ok(
      await build(
        session,
        company,
        user,
        customer,
        {**BASE_HEADER, "payment_link_url": "  https://buy.stripe.com/test_abc123  ", "items": [line("Konsult", 1, "tim", 1000, 25)]},
      )
    )
    assert with_link.invoice_fields["payment_link_url"] == "https://buy.stripe.com/test_abc123"
    without_link = ok(await build(session, company, user, customer, {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000, 25)]}))
    assert "payment_link_url" in without_link.invoice_fields
    assert without_link.invoice_fields["payment_link_url"] is None

  async def test_writes_qr_mode_only_when_the_input_carries_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer()

    async def fields(**extra: Any) -> dict[str, Any]:
      return ok(await build(session, company, user, customer, {**BASE_HEADER, **extra, "items": [line("Konsult", 1, "tim", 1000, 25)]})).invoice_fields

    assert (await fields(qr_mode="swish"))["qr_mode"] == "swish"
    with_null = await fields(qr_mode=None)
    assert "qr_mode" in with_null
    assert with_null["qr_mode"] is None
    assert "qr_mode" not in await fields()

  async def test_handles_a_mixed_rate_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(
      await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [line("Tjänst", 1, "st", 1000, 25), line("Bok", 1, "st", 1000, 6)]})
    )
    assert result.invoice_fields["vat_rate"] is None
    assert result.invoice_fields["vat_amount"] == 250 + 60

  async def test_zeroes_vat_when_the_company_is_not_vat_registered(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000, 25)]}, vat_registered=False))
    assert result.invoice_fields["vat_amount"] == 0
    assert result.invoice_fields["total"] == 1000
    assert result.invoice_fields["vat_treatment"] == "exempt"
    assert result.items[0]["vat_rate"] == 0

  async def test_rejects_a_vat_rate_that_is_not_a_swedish_rate_at_all(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build(session, company, user, make_customer(**DE_VALIDATED), {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000, 10)]})
    assert not result.ok
    assert result.code == "INVOICE_CREATE_VAT_RULE_VIOLATION"

  async def test_keeps_a_genuine_eu_b2b_consulting_line_at_0_with_the_reverse_charge_notation(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build(session, company, user, make_customer(**DE_VALIDATED), {**BASE_HEADER, "items": [line("Konsult", 10, "tim", 1000, 0)]}))
    fields = result.invoice_fields
    assert fields["vat_amount"] == 0
    assert fields["vat_treatment"] == "reverse_charge"
    assert fields["moms_ruta"] == "39"
    assert "Article 196" in fields["reverse_charge_text"]
    assert result.items[0]["vat_rate"] == 0

  async def test_defaults_an_eu_b2b_line_with_no_explicit_rate_to_0_never_to_25(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build(session, company, user, make_customer(**DE_VALIDATED), {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000)]}))
    assert result.invoice_fields["vat_amount"] == 0
    assert result.invoice_fields["vat_treatment"] == "reverse_charge"
    assert "Article 196" in result.invoice_fields["reverse_charge_text"]

  async def test_accepts_a_taxed_where_performed_line_to_an_eu_business_and_drops_the_rc_notation(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = ok(
      await build(session, company, user, make_customer(**DE_VALIDATED), {**BASE_HEADER, "items": [line("Hotellnatt Stockholm", 2, "natt", 1000, 12)]})
    )
    fields = result.invoice_fields
    assert fields["vat_amount"] == 240
    assert fields["total"] == 2240
    assert fields["reverse_charge_text"] is None
    assert fields["vat_treatment"] != "reverse_charge"
    assert fields["moms_ruta"] == "05"
    assert result.items[0]["vat_rate"] == 12
    assert result.items[0]["vat_amount"] == 240

  async def test_accepts_a_taxed_where_performed_line_to_a_non_eu_business_and_drops_the_export_notation(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = make_customer(customer_type="non_eu_business")
    result = ok(await build(session, company, user, customer, {**BASE_HEADER, "items": [line("Konferensbiljett", 1, "st", 1000, 6)]}))
    fields = result.invoice_fields
    assert fields["vat_amount"] == 60
    assert fields["reverse_charge_text"] is None
    assert fields["vat_treatment"] != "export"
    assert fields["moms_ruta"] == "05"

  async def test_keeps_a_non_eu_business_consulting_line_at_0_with_the_export_notation(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="non_eu_business")
    result = ok(await build(session, company, user, customer, {**BASE_HEADER, "items": [line("Konsult", 5, "tim", 1000, 0)]}))
    fields = result.invoice_fields
    assert fields["vat_amount"] == 0
    assert fields["vat_treatment"] == "export"
    assert fields["moms_ruta"] == "40"
    assert "ML 6 kap. 33 §" in fields["reverse_charge_text"]

  async def test_keeps_the_rc_notation_on_a_mixed_invoice_that_still_has_zero_rated_lines(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(
      await build(
        session,
        company,
        user,
        make_customer(**DE_VALIDATED),
        {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000, 0), line("Hotellnatt Stockholm", 1, "natt", 1000, 12)]},
      )
    )
    fields = result.invoice_fields
    assert fields["vat_amount"] == 120
    assert fields["vat_treatment"] == "reverse_charge"
    assert fields["moms_ruta"] == "39"
    assert "Article 196" in fields["reverse_charge_text"]
    assert fields["vat_rate"] is None

  async def test_excludes_free_text_rows_from_totals(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(
      await build(
        session, company, user, make_customer(), {**BASE_HEADER, "items": [line("Rubrik", 0, "", 0, 0, line_type="text"), line("Konsult", 2, "tim", 500, 25)]}
      )
    )
    assert result.invoice_fields["subtotal"] == 1000
    assert result.invoice_fields["vat_amount"] == 250
    matches(result.items[0], {"line_type": "text", "line_total": 0, "vat_amount": 0})


RUT_ITEM = line("Städning", 10, "tim", 500, 25, deduction_type="rut", work_type="STAD", labor_hours=10)
STORED = {"encrypted": "stored-ciphertext", "last4": "1234"}


class TestStoredRotRutPersonnummer:
  async def test_keeps_the_stored_ciphertext_when_the_edit_leaves_personnummer_empty(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="individual")
    result = ok(await build(session, company, user, customer, {**BASE_HEADER, "items": [dict(RUT_ITEM)]}, existing_personnummer=STORED))
    assert result.invoice_fields["deduction_personnummer_encrypted"] == "stored-ciphertext"
    assert result.invoice_fields["deduction_personnummer_last4"] == "1234"

  async def test_still_rejects_a_deduction_invoice_with_no_personnummer_anywhere(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build(session, company, user, make_customer(customer_type="individual"), {**BASE_HEADER, "items": [dict(RUT_ITEM)]})
    assert not result.ok
    assert result.code == "INVOICE_CREATE_ROT_RUT_VALIDATION"

  async def test_does_not_resurrect_the_stored_personnummer_when_all_deduction_lines_are_removed(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = make_customer(customer_type="individual")
    result = ok(
      await build(session, company, user, customer, {**BASE_HEADER, "items": [line("Vanlig tjänst", 1, "st", 100, 25)]}, existing_personnummer=STORED)
    )
    assert result.invoice_fields["deduction_personnummer_encrypted"] is None
    assert result.invoice_fields["deduction_personnummer_last4"] is None


class TestKundkortPersonnummerFallback:
  async def test_falls_back_to_the_customer_card_personal_number_when_the_field_is_empty(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="individual", personal_number=salary_service.encrypt_personnummer("199001019802"))
    result = ok(await build(session, company, user, customer, {**BASE_HEADER, "items": [dict(RUT_ITEM)]}))
    assert result.invoice_fields["deduction_personnummer_last4"] == "9802"
    assert salary_service.decrypt_personnummer(result.invoice_fields["deduction_personnummer_encrypted"]) == "199001019802"

  async def test_expands_a_10_digit_legacy_plaintext_kundkort_value_to_12_digits(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="individual", personal_number="900101-9802")
    result = ok(await build(session, company, user, customer, {**BASE_HEADER, "items": [dict(RUT_ITEM)]}))
    assert result.invoice_fields["deduction_personnummer_last4"] == "9802"
    assert salary_service.decrypt_personnummer(result.invoice_fields["deduction_personnummer_encrypted"]) == "199001019802"

  async def test_lets_a_typed_personnummer_win_over_the_customer_card(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="individual", personal_number="250101-0025")
    result = ok(await build(session, company, user, customer, {**BASE_HEADER, "deduction_personnummer": "199001019802", "items": [dict(RUT_ITEM)]}))
    assert result.invoice_fields["deduction_personnummer_last4"] == "9802"
    assert salary_service.decrypt_personnummer(result.invoice_fields["deduction_personnummer_encrypted"]) == "199001019802"

  async def test_lets_the_stored_draft_personnummer_outrank_the_customer_card(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="individual", personal_number="900101-9802")
    result = ok(await build(session, company, user, customer, {**BASE_HEADER, "items": [dict(RUT_ITEM)]}, existing_personnummer=STORED))
    assert result.invoice_fields["deduction_personnummer_encrypted"] == "stored-ciphertext"
    assert result.invoice_fields["deduction_personnummer_last4"] == "1234"

  async def test_treats_an_invalid_kundkort_value_as_absent_and_still_requires_a_typed_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="individual", personal_number="900101-9803")
    result = await build(session, company, user, customer, {**BASE_HEADER, "items": [dict(RUT_ITEM)]})
    assert not result.ok
    assert result.code == "INVOICE_CREATE_ROT_RUT_VALIDATION"


class TestKundkortFallbackCustomerTypeGate:
  async def test_never_claims_on_a_stray_personal_number_of_a_non_individual_customer(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="swedish_business", personal_number="900101-9802")
    result = await build(session, company, user, customer, {**BASE_HEADER, "items": [dict(RUT_ITEM)]})
    assert not result.ok
    assert result.code == "INVOICE_CREATE_ROT_RUT_VALIDATION"

  async def test_writes_valid_until_for_a_quote_mirrors_it_into_due_date_and_keeps_nothing_owed(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(
      await build(
        session, company, user, make_customer(), {**BASE_HEADER, "valid_until": "2026-08-01", "items": [line("Offererat arbete", 2, "tim", 1000, 25)]}, "quote"
      )
    )
    fields = result.invoice_fields
    assert fields["document_type"] == "quote"
    assert fields["valid_until"] == "2026-08-01"
    assert fields["due_date"] == "2026-08-01"
    assert "quote_status" not in fields
    assert fields["total"] == 2500
    assert fields["remaining_amount"] == 0
    assert fields["deduction_total"] == 0

  async def test_leaves_the_quote_columns_null_on_every_other_document_type(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(
      await build(session, company, user, make_customer(), {**BASE_HEADER, "valid_until": "2026-08-01", "items": [line("Konsult", 1, "tim", 1000, 25)]})
    )
    assert result.invoice_fields["valid_until"] is None
    assert "quote_status" not in result.invoice_fields
    assert result.invoice_fields["due_date"] == BASE_HEADER["due_date"]

  async def test_drops_sales_order_item_id_on_quote_lines(self, session: AsyncSession, company: UUID, user: User) -> None:
    item = line("Orderrad", 1, "st", 1000, 25, sales_order_item_id="33333333-3333-4333-8333-333333333333")
    result = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "valid_until": "2026-08-01", "items": [item]}, "quote"))
    assert result.items[0]["sales_order_item_id"] is None


async def insert_article(session: AsyncSession, company_id: UUID, user_id: UUID) -> str:
  article_id = uuid4()
  await session.execute(
    text("INSERT INTO articles (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Konsulttimme')"), {"id": article_id, "u": user_id, "c": company_id}
  )
  return str(article_id)


class TestArticleCompanyScope:
  async def test_refuses_an_article_id_the_company_scoped_select_cannot_see(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    foreign = await insert_article(session, other, user.id)
    result = await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000, 25, article_id=foreign)]})
    assert not result.ok
    assert result.code == "INVOICE_CREATE_ARTICLE_INVALID"
    assert result.details == {"invalidArticleIds": [foreign]}

  async def test_accepts_company_owned_articles_deduping_repeated_ids_into_one_select(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    article_a = await insert_article(session, company, user.id)
    article_b = await insert_article(session, company, user.id)
    reads = record_article_reads(session, monkeypatch)
    result = ok(
      await build(
        session,
        company,
        user,
        make_customer(),
        {
          **BASE_HEADER,
          "items": [
            line("Rad 1", 1, "st", 100, 25, article_id=article_a),
            line("Rad 2", 2, "st", 100, 25, article_id=article_a),
            line("Rad 3", 1, "st", 100, 25, article_id=article_b),
          ],
        },
      )
    )
    assert [i["article_id"] for i in result.items] == [article_a, article_a, article_b]
    assert reads == [[article_a, article_b]]

  async def test_never_queries_articles_when_no_product_line_carries_an_article_id(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reads = record_article_reads(session, monkeypatch)
    result = await build(
      session,
      company,
      user,
      make_customer(),
      {
        **BASE_HEADER,
        "items": [
          line("Konsult", 1, "tim", 1000, 25),
          {"line_type": "text", "description": "Fri text", "quantity": 0, "unit": "", "unit_price": 0, "article_id": str(uuid4())},
        ],
      },
    )
    assert result.ok
    assert reads == []

  async def test_surfaces_a_db_error_on_the_article_lookup_as_db_error_not_as_a_refusal(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await upsert_settings(session, company, user.id, vat_registered=True)
    article = await insert_article(session, company, user.id)
    with failing_reads(session, monkeypatch, "articles"):
      result = await build_invoice_write_data(
        session,
        company_id=company,
        customer=make_customer(),
        document_type="invoice",
        input_={**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000, 25, article_id=article)]},
      )
    assert not result.ok
    assert result.db_error is not None
    assert result.code is None


def record_article_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
  """The ids each articles select asked for (the TS's findCall('articles', 'in'))."""
  original = session.execute
  reads: list[list[str]] = []

  async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    if "FROM articles" in str(statement):
      reads.append(list(params["ids"]))
    return await original(statement, params, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return reads


def eu_unvalidated() -> dict[str, Any]:
  return make_customer(id="cust-de", customer_type="eu_business", vat_number="DE123456789", vat_number_validated=False, country="DE")


class TestVatTreatmentWarnings:
  async def test_explains_why_an_eu_business_customer_without_a_validated_number_gets_25(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build(session, company, user, eu_unvalidated(), {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000)]}))
    assert result.invoice_fields["vat_treatment"] == "standard_25"
    assert result.invoice_fields["vat_amount"] == 250
    assert [w["code"] for w in result.warnings] == ["EU_BUSINESS_VAT_NUMBER_NOT_VALIDATED"]
    assert result.warnings[0]["remediation"]["args"]["customer_id"] == "cust-de"

  async def test_reads_the_rates_off_the_stored_rows(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="eu_business", vat_number="DE1", vat_number_validated=True, country="DE")
    result = ok(
      await build(
        session,
        company,
        user,
        customer,
        {
          **BASE_HEADER,
          "items": [line("Rubrik", 0, "", 0, 25, line_type="text"), line("Konsult", 1, "tim", 1000), line("Hotellnatt", 1, "st", 1000, 12)],
        },
      )
    )
    assert [w["code"] for w in result.warnings] == ["SWEDISH_VAT_TO_REVERSE_CHARGE_CUSTOMER"]
    assert "Svensk moms (12 %)" in result.warnings[0]["message_sv"]

  async def test_is_empty_for_a_domestic_customer_a_non_momsregistrerad_seller_and_a_delivery_note(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    domestic = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000, 25)]}))
    assert domestic.warnings == []
    unregistered = ok(await build(session, company, user, eu_unvalidated(), {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000)]}, vat_registered=False))
    assert unregistered.warnings == []
    delivery_note = ok(await build(session, company, user, eu_unvalidated(), {**BASE_HEADER, "items": [line("Konsult", 1, "tim", 1000)]}, "delivery_note"))
    assert delivery_note.warnings == []


# ── build-invoice-write-fx.test.ts ──────────────────────────────────────────────────────────────────────────────────


class FakeFetch:
  def __init__(self) -> None:
    self.urls: list[str] = []
    self.status: int | None = None

  async def __call__(self, url: str, init: Any = None) -> httpx.Response:
    self.urls.append(url)
    if self.status is None:
      raise AssertionError(f"unexpected fetch {url}")
    return httpx.Response(self.status, content=b"", headers={"retry-after": "0"})


@pytest.fixture
def fetch(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeFetch]:
  fake = FakeFetch()
  monkeypatch.setattr(fetch_module, "fetch", fake)

  async def no_wait(_delay: float) -> None:
    return None

  monkeypatch.setattr(riksbanken.asyncio, "sleep", no_wait)
  yield fake


async def cache_rate(session: AsyncSession, rate_date: str, rate: str, observation_date: str) -> None:
  await session.execute(
    text("""
      INSERT INTO exchange_rates (currency, rate_date, rate, observation_date, source) VALUES ('EUR', :d, :r, :o, 'riksbanken')
      ON CONFLICT (currency, rate_date) DO UPDATE SET rate = EXCLUDED.rate, observation_date = EXCLUDED.observation_date
    """),
    {"d": date.fromisoformat(rate_date), "r": Decimal(rate), "o": date.fromisoformat(observation_date)},
  )


@pytest_asyncio.fixture
async def eur_cache(session: AsyncSession) -> None:
  """An empty EUR cache: the shared reference table starts with nothing the cases did not put there."""
  await session.execute(text("DELETE FROM exchange_rates WHERE currency = 'EUR'"))


# EU business with a validated VAT number: reverse charge, 0 % is the only allowed rate.
EU_CUSTOMER = make_customer(customer_type="eu_business", vat_number_validated=True)
FX_INPUT: dict[str, Any] = {
  "customer_id": "customer-1",
  "invoice_date": "2026-06-15",
  "due_date": "2026-07-15",
  "currency": "EUR",
  "items": [line("Konsult", 10, "tim", 100, 0)],
}


async def build_fx(session: AsyncSession, company: UUID, user: User, **input_: Any) -> BuildResult:
  items = [dict(i) for i in input_.pop("items", FX_INPUT["items"])]
  return await build(session, company, user, EU_CUSTOMER, {**FX_INPUT, **input_, "items": items})


@pytest.mark.usefixtures("eur_cache")
class TestExchangeRate:
  async def test_reads_the_taxable_event_rate_from_the_exchange_rates_cache_instead_of_calling_riksbanken(
    self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch
  ) -> None:
    # Only the invoice date holds a row: a lookup for today would miss it.
    await cache_rate(session, "2026-06-15", "11.2345", "2026-06-15")
    result = ok(await build_fx(session, company, user))
    assert result.invoice_fields["exchange_rate"] == 11.2345
    assert result.invoice_fields["exchange_rate_date"] == "2026-06-15"
    assert result.invoice_fields["total_sek"] == pytest.approx(1000 * 11.2345, abs=5e-7)
    assert fetch.urls == []

  async def test_uses_delivery_date_the_taxable_event_when_it_differs_from_the_invoice_date(
    self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch
  ) -> None:
    await cache_rate(session, "2026-05-20", "11.0", "2026-05-20")
    await cache_rate(session, "2026-06-15", "12.0", "2026-06-15")
    result = ok(await build_fx(session, company, user, delivery_date="2026-05-20"))
    assert result.invoice_fields["exchange_rate"] == 11.0
    assert result.invoice_fields["exchange_rate_date"] == "2026-05-20"
    assert fetch.urls == []

  async def test_falls_back_to_the_latest_cached_observation_when_riksbanken_rate_limits(
    self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch
  ) -> None:
    fetch.status = 429
    # No row for the invoice date; the latest on or before it, and one after it the fallback must not take.
    await cache_rate(session, "2026-06-12", "11.11", "2026-06-12")
    await cache_rate(session, "2026-06-20", "13.0", "2026-06-20")
    result = ok(await build_fx(session, company, user))
    assert result.invoice_fields["exchange_rate"] == 11.11
    assert result.invoice_fields["exchange_rate_date"] == "2026-06-12"

  async def test_leaves_the_sek_columns_null_when_neither_riksbanken_nor_the_cache_can_answer(
    self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch
  ) -> None:
    fetch.status = 429
    result = ok(await build_fx(session, company, user))
    assert result.invoice_fields["exchange_rate"] is None
    assert result.invoice_fields["total_sek"] is None

  async def test_never_queries_exchange_rates_for_a_sek_invoice(
    self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with failing_reads(session, monkeypatch, "exchange_rates") as refused:
      result = await build_fx(session, company, user, currency="SEK")
    assert result.ok
    assert refused == []
    assert fetch.urls == []

  async def test_populates_the_sek_twin_columns_for_a_sek_invoice_instead_of_leaving_them_null(
    self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch
  ) -> None:
    result = ok(await build_fx(session, company, user, currency="SEK"))
    fields = result.invoice_fields
    assert fields["exchange_rate"] is None
    assert (fields["subtotal_sek"], fields["vat_amount_sek"], fields["total_sek"]) == (1000, 0, 1000)

  async def test_rounds_the_sek_twins_to_the_ore_for_a_sek_invoice_with_float_dust_line_math(
    self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch
  ) -> None:
    result = ok(await build_fx(session, company, user, currency="SEK", items=[line("Konsult", 3, "tim", 33.33, 0)]))
    assert result.invoice_fields["subtotal_sek"] == 99.99
    assert result.invoice_fields["total_sek"] == 99.99


# ── build-invoice-write-gron-teknik.test.ts ─────────────────────────────────────────────────────────────────────────

PNR = "199110306645"
GRON_HEADER: dict[str, Any] = {
  "customer_id": "customer-1",
  "invoice_date": "2026-09-15",
  "due_date": "2026-10-15",
  "currency": "SEK",
  "deduction_personnummer": PNR,
  "deduction_housing_designation": "Exempelby 1:1",
}
LABOUR = line("Montage solceller", 24, "tim", 750, 25, deduction_type="gron_teknik", work_type="INSTALLATION_SOLCELLER", labor_hours=24)
PANELS = line("Solpaneler och växelriktare", 1, "st", 60000, 25, deduction_type="gron_teknik", work_type="INSTALLATION_SOLCELLER")
BATTERY = line("Batterilager med montage", 1, "st", 40000, 25, deduction_type="gron_teknik", work_type="INSTALLATION_LAGRING", labor_hours=6)
TRAVEL = line("Resa", 1, "st", 1000, 25)


async def build_gron(
  session: AsyncSession, company: UUID, user: User, items: list[dict[str, Any]], document_type: str = "invoice", **input_: Any
) -> BuildResult:
  header = {k: v for k, v in {**GRON_HEADER, **input_}.items() if v is not None}
  return await build(session, company, user, make_customer(customer_type="individual"), {**header, "items": [dict(i) for i in items]}, document_type)


def refusal(result: BuildResult) -> dict[str, Any]:
  return {"ok": result.ok, "code": result.code, "errors": (result.details or {}).get("errors")}


class TestGronTeknik:
  async def test_computes_the_reduction_per_installation_type_and_the_header_total_from_the_same_lines(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = ok(await build_gron(session, company, user, [LABOUR, PANELS, BATTERY, TRAVEL]))
    assert [row["deduction_amount"] for row in result.items] == [3375, 11250, 25000, 0]
    assert result.invoice_fields["deduction_total"] == 39625
    assert result.invoice_fields["total"] == 148750
    assert result.invoice_fields["remaining_amount"] == 109125
    assert result.invoice_fields["deduction_personnummer_last4"] == "6645"

  async def test_stamps_the_property_on_every_gron_teknik_line_and_keeps_it_off_unflagged_lines(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_gron(session, company, user, [LABOUR, PANELS, TRAVEL]))
    assert [row["housing_designation"] for row in result.items] == ["Exempelby 1:1", "Exempelby 1:1", None]
    assert [[row["deduction_type"], row["work_type"], row["labor_hours"]] for row in result.items] == [
      ["gron_teknik", "INSTALLATION_SOLCELLER", 24],
      ["gron_teknik", "INSTALLATION_SOLCELLER", None],
      [None, None, None],
    ]

  async def test_accepts_a_bostadsratt_instead_of_a_fastighetsbeteckning(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(
      await build_gron(
        session, company, user, [LABOUR], deduction_housing_designation=None, deduction_apartment_number="1201", deduction_brf_org_number="799900-0040"
      )
    )
    matches(result.items[0], {"apartment_number": "1201", "brf_org_number": "799900-0040"})

  async def test_refuses_a_gron_teknik_invoice_without_the_property(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_gron(session, company, user, [LABOUR], deduction_housing_designation=None)
    assert refusal(result) == {"ok": False, "code": "INVOICE_CREATE_ROT_RUT_VALIDATION", "errors": [GRON_TEKNIK_INVOICE_ERRORS["propertyMissing"]]}

  async def test_refuses_gron_teknik_next_to_rot_on_one_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    rot = {**TRAVEL, "deduction_type": "rot", "work_type": "EL", "labor_hours": 2}
    result = await build_gron(session, company, user, [LABOUR, rot])
    assert refusal(result) == {"ok": False, "code": "INVOICE_CREATE_ROT_RUT_VALIDATION", "errors": [DEDUCTION_LINE_ERRORS["gronTeknikMixed"]]}

  async def test_refuses_an_installation_type_without_hours_on_any_of_its_rows(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_gron(session, company, user, [PANELS])
    assert refusal(result) == {"ok": False, "code": "INVOICE_CREATE_ROT_RUT_VALIDATION", "errors": [DEDUCTION_LINE_ERRORS["gronTeknikHoursMissing"]]}

  async def test_stores_the_installation_type_trimmed(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_gron(session, company, user, [{**LABOUR, "work_type": "  INSTALLATION_SOLCELLER "}]))
    matches(result.items[0], {"work_type": "INSTALLATION_SOLCELLER", "deduction_amount": 3375})

  async def test_never_books_a_deduction_on_a_quote(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_gron(session, company, user, [LABOUR], "quote", valid_until="2026-10-15"))
    assert result.invoice_fields["deduction_total"] == 0
    matches(result.items[0], {"deduction_type": None, "deduction_amount": 0})


# ── build-invoice-write-vat-override.test.ts ────────────────────────────────────────────────────────────────────────

VAT_HEADER: dict[str, Any] = {"customer_id": "customer-1", "invoice_date": "2026-09-27", "due_date": "2026-10-27", "currency": "SEK"}
GOODS = line("Pallställ", 2, "st", 5000)
SWEDISH_BUYER = make_customer(customer_type="swedish_business", country="SE", vat_number="SE556677889901")
GERMAN_BUYER = make_customer(customer_type="eu_business", country="DE", vat_number="DE811234567", vat_number_validated=True)
STORED_EXPORT = {"vat_treatment": "export", "delivery_country": "NO"}


async def build_vat(
  session: AsyncSession,
  company: UUID,
  user: User,
  customer: dict[str, Any],
  items: list[dict[str, Any]],
  *,
  vat_registered: bool = True,
  existing_vat_override: dict[str, Any] | None = None,
  **input_: Any,
) -> BuildResult:
  return await build(
    session,
    company,
    user,
    customer,
    {**VAT_HEADER, **input_, "items": [dict(i) for i in items]},
    vat_registered=vat_registered,
    existing_vat_override=existing_vat_override,
  )


class TestPerInvoiceVatTreatment:
  async def test_leaves_the_customer_decided_invoice_unchanged_and_stores_no_statement(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_vat(session, company, user, SWEDISH_BUYER, [GOODS]))
    matches(
      result.invoice_fields,
      {
        "vat_treatment": "standard_25",
        "moms_ruta": "05",
        "reverse_charge_text": None,
        "vat_amount": 2500,
        "vat_treatment_override": None,
        "delivery_country": None,
      },
    )
    assert result.items[0]["vat_rate"] == 25

  async def test_export_of_goods_to_norway_for_a_swedish_buyer(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_vat(session, company, user, SWEDISH_BUYER, [GOODS], vat_treatment="export", delivery_country="NO"))
    matches(
      result.invoice_fields,
      {
        "vat_treatment": "export",
        "vat_rate": 0,
        "moms_ruta": "36",
        "reverse_charge_text": EXPORT_GOODS_NOTICE_SV,
        "subtotal": 10000,
        "vat_amount": 0,
        "total": 10000,
        "vat_treatment_override": "export",
        "delivery_country": "NO",
      },
    )
    matches(result.items[0], {"vat_rate": 0, "vat_amount": 0})
    assert result.warnings == []

  async def test_intra_eu_supply_of_goods_ruta_35_and_the_article_138_notice(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_vat(session, company, user, GERMAN_BUYER, [{**GOODS, "vat_rate": 0}], vat_treatment="reverse_charge", delivery_country="DE"))
    matches(
      result.invoice_fields,
      {"vat_treatment": "reverse_charge", "moms_ruta": "35", "reverse_charge_text": EU_GOODS_SUPPLY_NOTICE, "vat_amount": 0, "delivery_country": "DE"},
    )

  async def test_refuses_a_swedish_rate_on_a_stated_goods_export(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_vat(session, company, user, SWEDISH_BUYER, [{**GOODS, "vat_rate": 25}], vat_treatment="export", delivery_country="NO")
    assert not result.ok
    assert result.code == "INVOICE_CREATE_VAT_RULE_VIOLATION"
    assert result.details is not None
    assert (result.details["attemptedRate"], result.details["allowedRates"]) == (25, [0])

  async def test_refuses_and_writes_nothing_when_the_facts_do_not_support_0(self, session: AsyncSession, company: UUID, user: User) -> None:
    mismatch = await build_vat(session, company, user, SWEDISH_BUYER, [GOODS], vat_treatment="export", delivery_country="DE")
    assert (mismatch.ok, mismatch.code) == (False, "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH")
    no_number = await build_vat(session, company, user, SWEDISH_BUYER, [GOODS], vat_treatment="reverse_charge", delivery_country="DE")
    assert (no_number.ok, no_number.code) == (False, "INVOICE_VAT_TREATMENT_BUYER_VAT_NUMBER_REQUIRED")
    assert no_number.details is not None
    assert no_number.details["reason"] == "not_another_member_state"
    no_country = await build_vat(session, company, user, SWEDISH_BUYER, [GOODS], vat_treatment="export")
    assert (no_country.ok, no_country.code) == (False, "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_REQUIRED")

  async def test_standard_swedish_vat_on_a_validated_eu_business_without_the_reverse_charge_warning(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = ok(await build_vat(session, company, user, GERMAN_BUYER, [GOODS], vat_treatment="standard"))
    matches(result.invoice_fields, {"vat_treatment": "standard_25", "moms_ruta": "05", "vat_amount": 2500})
    assert result.warnings == []

  async def test_refuses_a_stated_treatment_for_a_seller_outside_the_vat_register(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_vat(session, company, user, SWEDISH_BUYER, [GOODS], vat_registered=False, vat_treatment="export", delivery_country="NO")
    assert (result.ok, result.code) == (False, "INVOICE_VAT_TREATMENT_NOT_VAT_REGISTERED")

  async def test_refuses_periodisering_on_a_stated_goods_export(self, session: AsyncSession, company: UUID, user: User) -> None:
    accrued = {**GOODS, "accrual_period_start": "2026-10-01", "accrual_period_end": "2027-03-31"}
    result = await build_vat(session, company, user, SWEDISH_BUYER, [accrued], vat_treatment="export", delivery_country="NO")
    assert (result.ok, result.code, result.details) == (False, "INVOICE_CREATE_ACCRUAL_INVALID", {"reason": "vat_treatment", "vatTreatment": "export"})


class TestPerInvoiceVatTreatmentDraftEdits:
  async def test_keeps_the_stored_statement_when_the_edit_does_not_mention_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_vat(session, company, user, SWEDISH_BUYER, [{**GOODS, "vat_rate": 0}], existing_vat_override=STORED_EXPORT))
    matches(result.invoice_fields, {"vat_treatment": "export", "moms_ruta": "36", "vat_treatment_override": "export", "delivery_country": "NO"})

  async def test_replaces_the_pair_when_the_edit_sends_either_field(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_vat(session, company, user, SWEDISH_BUYER, [GOODS], existing_vat_override=STORED_EXPORT, vat_treatment="standard"))
    matches(result.invoice_fields, {"vat_treatment": "standard_25", "vat_treatment_override": "standard", "delivery_country": None})

  async def test_clears_the_statement_on_null_and_goes_back_to_the_customer(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_vat(session, company, user, SWEDISH_BUYER, [GOODS], existing_vat_override=STORED_EXPORT, vat_treatment=None, delivery_country=None))
    matches(result.invoice_fields, {"vat_treatment": "standard_25", "moms_ruta": "05", "vat_treatment_override": None, "delivery_country": None})

  async def test_re_validates_a_kept_statement(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_vat(session, company, user, SWEDISH_BUYER, [{**GOODS, "vat_rate": 25}], existing_vat_override=STORED_EXPORT)
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_VAT_RULE_VIOLATION")
