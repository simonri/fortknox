"""Ports of src/lib/invoices/__tests__/build-invoice-write.test.ts (43 cases), build-invoice-write-fx.test.ts (9),
build-invoice-write-gron-teknik.test.ts (8), build-invoice-write-vat-override.test.ts (22),
build-invoice-write-accrual.test.ts (10), build-invoice-write-article-type.test.ts (7) and
build-invoice-write-deduction-document-type.test.ts (6): buildInvoiceWriteData against the migrated database.

The TS queued the company_settings read; here it is the company's settings row. The articles lookup reads real rows
(another company's article is the one the company-scoped select cannot see), and its queued `{ error }` is a read the
database refuses. The FX cases keep the TS's point (the REAL riksbanken module, only `fetch` faked): the
exchange_rates cache is real rows, and the recorded `.eq`/`.lte` filters become the rows the builder could only have
reached through them. Real VAT, ROT/RUT and personnummer rules; the salary helpers are the conftest's owner fakes.
"""

from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common import fetch as fetch_module
from api.currency import riksbanken
from api.invoices.build_invoice_write import BuildResult, build_invoice_write_data
from api.invoices.rot_rut_rules import DEDUCTION_INVOICE_ONLY_ERROR, GRON_TEKNIK_INVOICE_ERRORS
from api.invoices.rounding import get_amount_to_pay
from api.invoices.service import DEDUCTION_LINE_ERRORS
from api.invoices.vat_rules import DOMESTIC_REVERSE_CHARGE_NOTICE, EU_GOODS_SUPPLY_NOTICE, EXPORT_GOODS_NOTICE_SV, OUTSIDE_SCOPE_NOTICE_SV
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

  async def test_stores_ore_exact_line_and_header_amounts_for_a_three_decimal_unit_price(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The line used to store 99.999 and the header total 124.999, which no payment of 125.00 could match.
    item = line("Deposition", 3, "st", 33.333, 25)
    result = ok(await build(session, company, user, make_customer(customer_type="individual"), {**BASE_HEADER, "items": [item]}))
    matches(result.items[0], {"line_total": 100, "vat_amount": 25})
    matches(result.invoice_fields, {"subtotal": 100, "vat_amount": 25, "total": 125, "total_sek": 125, "remaining_amount": 125})

  async def test_rounds_an_exact_half_ore_of_line_vat_up_on_the_row_and_in_the_header(self, session: AsyncSession, company: UUID, user: User) -> None:
    # crm#1343: 5713 st x 0,10 kr = 571,30 kr at 25 % is exactly 142,825 kr VAT, which the row used to store as 142,82
    # while the Peppol readiness check expected 142,83.
    result = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [line("Etikett", 5713, "st", 0.1, 25)]}))
    matches(result.items[0], {"line_total": 571.3, "vat_amount": 142.83})
    matches(
      result.invoice_fields,
      {
        "subtotal": 571.3,
        "vat_amount": 142.83,
        "total": 714.13,
        "vat_amount_sek": 142.83,
        "remaining_amount": 714.13,
      },
    )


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


class TestWholeKronaDeduction:
  async def write(self, session: AsyncSession, company: UUID, user: User, *unit_prices: float) -> BuildResult:
    customer = make_customer(customer_type="individual", personal_number=salary_service.encrypt_personnummer("199001019802"))
    items = [line("Städning", 1, "st", price, 25, deduction_type="rut", work_type="STAD", labor_hours=1) for price in unit_prices]
    return ok(await build(session, company, user, customer, {**BASE_HEADER, "items": items}))

  async def test_stores_the_418_kr_skatteverket_pays_not_418_75_so_att_betala_is_420(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await self.write(session, company, user, 670)
    matches(result.invoice_fields, {"total": 837.5, "deduction_total": 418})
    assert result.items[0]["deduction_amount"] == 418
    # 837,50 rounds to 838 (öresavrundning); 838 - 418 = 420, a whole-krona amount within the öre band of the 419,50
    # the books expect.
    assert get_amount_to_pay({**result.invoice_fields, "ore_rounding": True}, None).to_pay == 420

  async def test_stores_per_line_amounts_that_add_up_to_the_whole_krona_header(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await self.write(session, company, user, 670, 100)
    assert [i["deduction_amount"] for i in result.items] == [418.5, 62.5]
    assert result.invoice_fields["deduction_total"] == 481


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

  async def test_copies_each_articles_number_onto_its_lines_and_leaves_free_text_and_text_rows_without_one(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """crm#1084."""
    article_a = await insert_article(session, company, user.id)
    article_b = await insert_article(session, company, user.id)
    await session.execute(text("UPDATE articles SET article_number = ' A-100 ' WHERE id = :i"), {"i": UUID(article_a)})
    await session.execute(text("UPDATE articles SET article_number = NULL WHERE id = :i"), {"i": UUID(article_b)})
    article_reads = record_article_reads(session, monkeypatch)
    items = [
      line("Rad 1", 1, "st", 100, 25, article_id=article_a),
      line("Rad 2", 1, "st", 100, 25, article_id=article_b),
      line("Fri rad", 1, "st", 100, 25),
      {"line_type": "text", "description": "Avser oktober", "quantity": 0, "unit": "", "unit_price": 0},
    ]
    result = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "items": items}))
    assert [i["article_number"] for i in result.items] == ["A-100", None, None, None]
    # Read from the same company-scoped select as the tenancy check.
    assert article_reads == [[article_a, article_b]]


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


class TestLoanInvoiceRows:
  """Amortization and interest accounts (PH 246)."""

  async def test_accepts_a_0_amortization_row_on_1385_and_a_0_interest_row_on_8251(
    self, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, dict[str, Any]]]
  ) -> None:
    for number in ("1385", "8251"):
      await insert_account(session, company, user.id, number)
    items = [
      line("Amortering", 1, "st", 10000, 0, revenue_account="1385"),
      line("Ränta", 1, "st", 500, 0, revenue_account="8251"),
    ]
    result = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "items": items}))
    assert [i["revenue_account"] for i in result.items] == ["1385", "8251"]
    assert result.invoice_fields["vat_amount"] == 0
    assert [params["a"] for params in reads(statements, "chart_of_accounts")] == [["1385", "8251"]]

  async def test_refuses_an_interest_row_that_carries_vat(self, session: AsyncSession, company: UUID, user: User) -> None:
    items = [line("Ränta", 1, "st", 500, 25, revenue_account="8251")]
    result = await build(session, company, user, make_customer(), {**BASE_HEADER, "items": items})
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_POSTING_ACCOUNT_VAT_CONFLICT")

  async def test_refuses_an_active_cost_or_other_class_8_account_even_when_the_shape_check_was_skipped(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    for number in ("8410", "4010"):
      await insert_account(session, company, user.id, number)
    items = [line("Fel", 1, "st", 500, 0, revenue_account="8410"), line("Fel", 1, "st", 500, 0, revenue_account="4010")]
    result = await build(session, company, user, make_customer(), {**BASE_HEADER, "items": items})
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_REVENUE_ACCOUNT_INVALID")
    assert result.details == {"invalidAccounts": ["8410", "4010"]}


class TestKonsumentkreditlagen:
  """2026:1011."""

  LINE = line("Trädgårdsarbete", 1, "st", 1000, 25)
  FEE = line("Fakturaavgift", 1, "st", 49, 25)
  HEADER = {**BASE_HEADER, "invoice_date": "2026-12-01"}

  async def test_refuses_an_invoice_to_a_private_person_that_falls_due_later_than_50_days(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="individual")
    result = await build(session, company, user, customer, {**self.HEADER, "due_date": "2027-01-30", "items": [self.LINE]})
    assert (result.ok, result.code) == (False, "INVOICE_CONSUMER_CREDIT_TERMS_TOO_LONG")
    assert result.details is not None
    matches(result.details, {"latestDueDate": "2027-01-20", "countedFrom": "2026-12-01"})

  async def test_refuses_an_invoice_fee_line_on_an_invoice_to_a_private_person(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="individual")
    result = await build(session, company, user, customer, {**self.HEADER, "due_date": "2026-12-31", "items": [self.LINE, self.FEE]})
    assert (result.ok, result.code) == (False, "INVOICE_CONSUMER_CREDIT_FEE")
    assert result.details == {"lines": ["Fakturaavgift"]}

  async def test_lets_the_same_terms_and_fee_through_to_a_business_and_a_private_invoice_within_50_days(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    ok(await build(session, company, user, make_customer(), {**self.HEADER, "due_date": "2027-03-01", "items": [self.LINE, self.FEE]}))
    consumer = make_customer(customer_type="individual")
    ok(await build(session, company, user, consumer, {**self.HEADER, "due_date": "2027-01-20", "items": [self.LINE]}))


# ── build-invoice-write-fx.test.ts ──────────────────────────────────────────────────────────────────────────────────


class FakeFetch:
  def __init__(self) -> None:
    self.urls: list[str] = []
    self.status: int | None = None
    self.content = b""

  async def __call__(self, url: str, init: Any = None) -> httpx.Response:
    self.urls.append(url)
    if self.status is None:
      raise AssertionError(f"unexpected fetch {url}")
    return httpx.Response(self.status, content=self.content, headers={"retry-after": "0"})


@pytest.fixture
def fetch(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeFetch]:
  fake = FakeFetch()
  monkeypatch.setattr(fetch_module, "fetch", fake)

  async def no_wait(_delay: float) -> None:
    return None

  monkeypatch.setattr(riksbanken.asyncio, "sleep", no_wait)
  yield fake
  # A fetched year is memoised in-process: one test's Riksbanken must not answer the next one's.
  riksbanken.reset_exchange_rate_state_for_tests()


async def cache_rate(session: AsyncSession, rate_date: str, rate: str, observation_date: str, fetched_at: str | None = None) -> None:
  await session.execute(
    text("""
      INSERT INTO exchange_rates (currency, rate_date, rate, observation_date, source) VALUES ('EUR', :d, :r, :o, 'riksbanken')
      ON CONFLICT (currency, rate_date) DO UPDATE SET rate = EXCLUDED.rate, observation_date = EXCLUDED.observation_date
    """),
    {"d": date.fromisoformat(rate_date), "r": Decimal(rate), "o": date.fromisoformat(observation_date)},
  )
  if fetched_at is not None:
    await session.execute(
      text("UPDATE exchange_rates SET fetched_at = :f WHERE currency = 'EUR' AND rate_date = :d"),
      {"f": datetime.fromisoformat(fetched_at), "d": date.fromisoformat(rate_date)},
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
  async def test_stores_the_sek_twins_in_whole_ore(self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch) -> None:
    await cache_rate(session, "2026-06-15", "11.2345", "2026-06-15")
    # 10 x 100.01 = 1000.10 EUR; x 11.2345 = 11235.62345 SEK unrounded.
    fields = ok(await build_fx(session, company, user, items=[line("Konsult", 10, "tim", 100.01, 0)])).invoice_fields
    assert (fields["subtotal_sek"], fields["vat_amount_sek"], fields["total_sek"]) == (11235.62, 0, 11235.62)

  async def test_does_not_take_an_earlier_days_rate_cached_before_the_invoice_date_was_published(
    self, session: AsyncSession, company: UUID, user: User, fetch: FakeFetch
  ) -> None:
    # crm#1740. Riksbanken today: Friday 12 June and Monday 15 June are both published. The cached row was stored on the
    # Monday morning, before Monday's rate existed.
    fetch.status = 200
    fetch.content = b'[{"date": "2026-06-12", "value": "11.11"}, {"date": "2026-06-15", "value": "11.3"}]'
    await cache_rate(session, "2026-06-15", "11.11", "2026-06-12", fetched_at="2026-06-15T03:00:00+00:00")
    fields = ok(await build_fx(session, company, user)).invoice_fields
    assert len(fetch.urls) == 1
    assert (fields["exchange_rate"], fields["exchange_rate_date"], fields["total_sek"]) == (11.3, "2026-06-15", 11300)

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

  async def test_never_books_a_deduction_on_a_quote_a_gron_teknik_line_there_is_refused_not_saved_without_it(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = await build_gron(session, company, user, [LABOUR], "quote", valid_until="2026-10-15")
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_ROT_RUT_VALIDATION")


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


class TestDomesticReverseCharge:
  """Omvänd betalningsskyldighet for construction services (crm#1007)."""

  WORK = line("Snickeriarbete, kök", 10, "tim", 1000)

  async def test_a_swedish_buyer_with_a_vat_number_0_lines_ruta_41_the_notice_stored_statement(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_vat(session, company, user, SWEDISH_BUYER, [self.WORK], vat_treatment="reverse_charge_domestic"))
    matches(
      result.invoice_fields,
      {
        "vat_treatment": "reverse_charge_domestic",
        "vat_rate": 0,
        "moms_ruta": "41",
        "reverse_charge_text": DOMESTIC_REVERSE_CHARGE_NOTICE,
        "subtotal": 10000,
        "vat_amount": 0,
        "total": 10000,
        "vat_treatment_override": "reverse_charge_domestic",
        "delivery_country": None,
      },
    )
    # A line without vat_rate takes the treatment's 0 %, never the customer's 25 %.
    matches(result.items[0], {"vat_rate": 0, "vat_amount": 0})
    assert result.warnings == []

  async def test_refuses_a_swedish_rate_on_the_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_vat(session, company, user, SWEDISH_BUYER, [{**self.WORK, "vat_rate": 25}], vat_treatment="reverse_charge_domestic")
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_VAT_RULE_VIOLATION")
    matches(result.details or {}, {"attemptedRate": 25, "allowedRates": [0]})

  async def test_refuses_a_buyer_without_a_swedish_vat_number_and_a_private_person(self, session: AsyncSession, company: UUID, user: User) -> None:
    for customer, reason in (
      (make_customer(customer_type="swedish_business", country="SE", vat_number=None), "missing"),
      (make_customer(customer_type="individual", country="SE", vat_number=None), "private_person"),
      # The two reasons the TS case leaves out.
      (GERMAN_BUYER, "not_swedish_business"),
      (make_customer(customer_type="swedish_business", country="SE", vat_number="SE5566778899"), "not_swedish_vat_number"),
    ):
      result = await build_vat(session, company, user, customer, [self.WORK], vat_treatment="reverse_charge_domestic")
      assert (result.ok, result.code) == (False, "INVOICE_VAT_TREATMENT_DOMESTIC_BUYER_REQUIRED")
      matches(result.details or {}, {"reason": reason, "customer_id": customer["id"]})

  async def test_refuses_it_for_a_seller_outside_the_vat_register(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_vat(session, company, user, SWEDISH_BUYER, [self.WORK], vat_registered=False, vat_treatment="reverse_charge_domestic")
    assert (result.ok, result.code) == (False, "INVOICE_VAT_TREATMENT_NOT_VAT_REGISTERED")

  async def test_refuses_periodisering(self, session: AsyncSession, company: UUID, user: User) -> None:
    accrued = {**self.WORK, "vat_rate": 0, "accrual_period_start": "2026-10-01", "accrual_period_end": "2027-03-31"}
    result = await build_vat(session, company, user, SWEDISH_BUYER, [accrued], vat_treatment="reverse_charge_domestic")
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_ACCRUAL_INVALID")
    assert result.details == {"reason": "vat_treatment", "vatTreatment": "reverse_charge_domestic"}

  async def test_a_draft_edit_that_does_not_mention_it_keeps_it_null_clears_it_back_to_swedish_vat(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    stored = {"vat_treatment": "reverse_charge_domestic", "delivery_country": None}
    kept = ok(await build_vat(session, company, user, SWEDISH_BUYER, [self.WORK], existing_vat_override=stored))
    matches(kept.invoice_fields, {"vat_treatment": "reverse_charge_domestic", "moms_ruta": "41", "vat_treatment_override": "reverse_charge_domestic"})
    cleared = ok(await build_vat(session, company, user, SWEDISH_BUYER, [{**self.WORK, "vat_rate": 25}], existing_vat_override=stored, vat_treatment=None))
    matches(cleared.invoice_fields, {"vat_treatment": "standard_25", "moms_ruta": "05", "reverse_charge_text": None, "vat_treatment_override": None})


async def insert_account(session: AsyncSession, company_id: UUID, user_id: UUID, number: str, name: str = "Konto", rate: float | None = None) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
                                     is_active, default_vat_rate)
      VALUES (:u, :c, :n, :name, CAST(left(CAST(:n AS text), 1) AS int), left(CAST(:n AS text), 2), 'revenue', 'credit', true, :r)
      ON CONFLICT (company_id, account_number)
        DO UPDATE SET is_active = true, account_name = EXCLUDED.account_name, default_vat_rate = EXCLUDED.default_vat_rate
    """),
    {"u": user_id, "c": company_id, "n": number, "name": name, "r": None if rate is None else Decimal(str(rate))},
  )


class TestOutsideTheScopeOfSwedishVat:
  """A räntefaktura."""

  INTEREST = line("Dröjsmålsränta faktura 1042", 1, "st", 68.49, revenue_account="8313")

  @pytest.mark.parametrize("customer", [SWEDISH_BUYER, GERMAN_BUYER], ids=["a_swedish_buyer", "an_eu_buyer_with_a_validated_number"])
  async def test_0_lines_on_8313_no_ruta_the_outside_scope_notice_stored_statement(
    self, session: AsyncSession, company: UUID, user: User, customer: dict[str, Any]
  ) -> None:
    await insert_account(session, company, user.id, "8313")
    result = ok(await build_vat(session, company, user, customer, [self.INTEREST], vat_treatment="outside_scope"))
    matches(
      result.invoice_fields,
      {
        "vat_treatment": "outside_scope",
        "vat_rate": 0,
        "moms_ruta": None,
        "reverse_charge_text": OUTSIDE_SCOPE_NOTICE_SV,
        "subtotal": 68.49,
        "vat_amount": 0,
        "total": 68.49,
        "vat_treatment_override": "outside_scope",
        "delivery_country": None,
      },
    )
    matches(result.items[0], {"vat_rate": 0, "vat_amount": 0, "revenue_account": "8313"})
    assert result.warnings == []

  async def test_refuses_a_priced_line_that_is_not_on_an_interest_income_account(self, session: AsyncSession, company: UUID, user: User) -> None:
    items = [self.INTEREST, {**self.INTEREST, "revenue_account": None}, {**self.INTEREST, "revenue_account": "3001"}]
    result = await build_vat(session, company, user, SWEDISH_BUYER, items, vat_treatment="outside_scope")
    assert (result.ok, result.code, result.details) == (False, "INVOICE_VAT_TREATMENT_OUTSIDE_SCOPE_LINE", {"rows": [2, 3]})

  async def test_refuses_a_swedish_rate_interest_carries_no_vat(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_vat(session, company, user, SWEDISH_BUYER, [{**self.INTEREST, "vat_rate": 25}], vat_treatment="outside_scope")
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_VAT_RULE_VIOLATION")
    matches(result.details or {}, {"attemptedRate": 25, "allowedRates": [0]})

  async def test_refuses_periodisering(self, session: AsyncSession, company: UUID, user: User) -> None:
    accrued = {**self.INTEREST, "accrual_period_start": "2026-10-01", "accrual_period_end": "2027-03-31"}
    result = await build_vat(session, company, user, SWEDISH_BUYER, [accrued], vat_treatment="outside_scope")
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_ACCRUAL_INVALID")
    assert result.details == {"reason": "vat_treatment", "vatTreatment": "outside_scope"}


# ── build-invoice-write-accrual.test.ts ─────────────────────────────────────────────────────────────────────────────


def accrual_line(start: str, end: str, account: str | None = "2970") -> dict[str, Any]:
  period = {"accrual_period_start": start, "accrual_period_end": end, "accrual_balance_account": account}
  return line("Support november", 1, "st", 5000, 25, **period)


async def build_accrual(session: AsyncSession, company: UUID, user: User, items: list[dict[str, Any]], invoice_date: str = "2026-10-15") -> BuildResult:
  await upsert_settings(session, company, user.id, accounting_method="accrual")
  header = {"customer_id": "customer-1", "invoice_date": invoice_date, "due_date": "2026-11-14", "currency": "SEK"}
  return await build(session, company, user, make_customer(customer_type="swedish_business", country="SE"), {**header, "items": items})


class TestAccrualPeriods:
  async def test_keeps_november_only_on_an_october_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_accrual(session, company, user, [accrual_line("2026-11-01", "2026-11-30")]))
    matches(result.items[0], {**accrual_period("2026-11-01", "2026-11-30", "2970"), "line_total": 5000})

  async def test_refuses_a_period_lying_only_in_the_invoice_month_and_names_the_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_accrual(session, company, user, [accrual_line("2026-11-01", "2026-11-30"), accrual_line("2026-10-01", "2026-10-31")])
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_ACCRUAL_INVOICE_MONTH")
    assert result.details == {"rows": [2], "invoiceDate": "2026-10-15"}

  async def test_judges_the_effective_invoice_date(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_accrual(session, company, user, [accrual_line("2026-11-01", "2026-11-30")], "2026-11-03")
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_ACCRUAL_INVOICE_MONTH")

  async def test_keeps_august_september_on_1790_on_an_october_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_accrual(session, company, user, [accrual_line("2026-08-01", "2026-09-30", "1790")]))
    matches(result.items[0], {**accrual_period("2026-08-01", "2026-09-30", "1790"), "line_total": 5000})

  async def test_refuses_a_17xx_period_that_reaches_the_invoice_month_and_names_the_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    items = [accrual_line("2026-08-01", "2026-09-30", "1790"), accrual_line("2026-09-01", "2026-12-31", "1790")]
    result = await build_accrual(session, company, user, items)
    assert (result.ok, result.code) == (False, "INVOICE_ACCRUED_INCOME_PERIOD_INVALID")
    assert result.details == {"rows": [2], "invoiceDate": "2026-10-15"}

  async def test_keeps_the_same_period_on_29xx(self, session: AsyncSession, company: UUID, user: User) -> None:
    ok(await build_accrual(session, company, user, [accrual_line("2026-09-01", "2026-12-31")]))

  async def test_refuses_september_on_2970_on_an_october_invoice_naming_the_row_and_1790(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_accrual(session, company, user, [accrual_line("2026-11-01", "2026-12-31"), accrual_line("2026-09-01", "2026-09-30")])
    assert (result.ok, result.code) == (False, "INVOICE_DEFERRED_INCOME_PERIOD_PAST")
    assert result.details == {"rows": [2], "invoiceDate": "2026-10-15", "suggestedAccount": "1790"}

  async def test_stores_1790_when_the_account_is_omitted_so_the_months_book_as_upplupen_intakt(self, session: AsyncSession, company: UUID, user: User) -> None:
    omitted = accrual_line("2026-08-01", "2026-09-30")
    del omitted["accrual_balance_account"]
    assert ok(await build_accrual(session, company, user, [omitted])).items[0]["accrual_balance_account"] == "1790"

  async def test_stores_2970_when_the_account_is_omitted_for_months_from_the_invoice_month_on(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_accrual(session, company, user, [accrual_line("2026-11-01", "2027-04-30", None)]))
    assert result.items[0]["accrual_balance_account"] == "2970"

  async def test_keeps_an_overlapping_period_on_2970(self, session: AsyncSession, company: UUID, user: User) -> None:
    ok(await build_accrual(session, company, user, [accrual_line("2026-09-01", "2026-11-30")]))

  async def test_refuses_a_deferral_when_the_accounting_method_cannot_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    """Not in the TS suite: the fail-closed method check (accounted#58) on a company without a settings row."""
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    input_ = {**VAT_HEADER, "items": [accrual_line("2026-11-01", "2026-11-30")]}
    result = await build_invoice_write_data(session, company_id=company, customer=SWEDISH_BUYER, document_type="invoice", input_=input_)
    assert (result.ok, result.code) == (False, "SETTINGS_ACCOUNTING_METHOD_MISSING")


def accrual_period(start: str, end: str, account: str) -> dict[str, Any]:
  return {"accrual_period_start": start, "accrual_period_end": end, "accrual_balance_account": account}


# ── build-invoice-write-deduction-document-type.test.ts ─────────────────────────────────────────────────────────────

RUT_LABOUR = line("Trädgårdsarbete", 16, "tim", 500, 25, deduction_type="rut", work_type="TRADGARD", labor_hours=16)
UNCLAIMED = {**RUT_LABOUR, "deduction_type": None, "work_type": None, "labor_hours": None}


async def build_deduction(session: AsyncSession, company: UUID, user: User, document_type: str, items: list[dict[str, Any]]) -> BuildResult:
  header = {
    "customer_id": "customer-1",
    "invoice_date": "2026-09-15",
    "due_date": "2026-10-15",
    "valid_until": "2026-10-15",
    "currency": "SEK",
    "deduction_personnummer": PNR,
  }
  return await build(session, company, user, make_customer(customer_type="individual"), {**header, "items": items}, document_type)


class TestDeductionOnADocumentThatIsNotAFaktura:
  async def test_names_the_documents_that_cannot_carry_a_claim(self) -> None:
    assert "offert, proforma eller följesedel" in DEDUCTION_INVOICE_ONLY_ERROR

  @pytest.mark.parametrize("document_type", ["quote", "proforma", "delivery_note"])
  async def test_refuses_a_rut_line_instead_of_storing_it_without_the_claim(self, session: AsyncSession, company: UUID, user: User, document_type: str) -> None:
    result = await build_deduction(session, company, user, document_type, [RUT_LABOUR])
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_ROT_RUT_VALIDATION")
    assert result.details == {"reason": "document_type", "documentType": document_type, "errors": [DEDUCTION_INVOICE_ONLY_ERROR], "warnings": []}

  async def test_refuses_an_incomplete_claim_on_a_quote_too(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await build_deduction(session, company, user, "quote", [{**RUT_LABOUR, "work_type": None, "labor_hours": None}])
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_ROT_RUT_VALIDATION")

  async def test_saves_a_quote_whose_lines_claim_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_deduction(session, company, user, "quote", [UNCLAIMED]))
    assert result.invoice_fields["deduction_total"] == 0
    matches(result.items[0], {"deduction_type": None, "deduction_amount": 0})

  async def test_ignores_a_deduction_flag_on_a_text_row_as_an_invoice_does(self, session: AsyncSession, company: UUID, user: User) -> None:
    note = line("Enligt överenskommelse", 0, "", 0, line_type="text", deduction_type="rut")
    result = ok(await build_deduction(session, company, user, "quote", [note, UNCLAIMED]))
    matches(result.items[0], {"line_type": "text", "deduction_type": None, "deduction_amount": 0})
    assert result.invoice_fields["deduction_total"] == 0

  async def test_still_books_the_claim_on_a_faktura(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = ok(await build_deduction(session, company, user, "invoice", [RUT_LABOUR]))
    assert result.invoice_fields["deduction_total"] > 0
    matches(result.items[0], {"deduction_type": "rut", "work_type": "TRADGARD", "labor_hours": 16})


# ── build-invoice-write-article-type.test.ts ────────────────────────────────────────────────────────────────────────


@pytest.fixture
def statements(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
  """Every statement and its parameters (the TS's findCall)."""
  original = session.execute
  recorded: list[tuple[str, dict[str, Any]]] = []

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    recorded.append((str(statement), args[0] if args else {}))
    return await original(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return recorded


def reads(statements: list[tuple[str, dict[str, Any]]], table: str) -> list[dict[str, Any]]:
  return [params for sql, params in statements if f"FROM {table} " in sql]


async def insert_typed_article(session: AsyncSession, company_id: UUID, user_id: UUID, type_: str, revenue_account: str | None = None) -> str:
  article_id = await insert_article(session, company_id, user_id)
  await session.execute(text("UPDATE articles SET type = :t, revenue_account = :r WHERE id = :i"), {"t": type_, "r": revenue_account, "i": UUID(article_id)})
  return article_id


async def book_sales(session: AsyncSession, company_id: UUID, account: str, credit: str, on: str) -> None:
  """A day of the posted ledger's per-account sums (the TS's queued ledger_account_days row)."""
  await session.execute(
    text("""
      INSERT INTO ledger_account_days (company_id, fiscal_period_id, account_number, entry_date, credit) VALUES (:c, :p, :a, :d, :credit)
    """),
    {"c": company_id, "p": uuid4(), "a": account, "d": date.fromisoformat(on), "credit": Decimal(credit)},
  )


def tjanst_row(article_id: str, **extra: Any) -> dict[str, Any]:
  return line("Konsult", 1, "tim", 1000, **{"vat_rate": 25, "article_id": article_id, **extra})


class TestArticleTypeAccountFollowsTheCompanyHistory:
  """crm#1661."""

  async def test_freezes_the_type_account_the_company_keeps_and_has_booked_sales_on_else_none(
    self, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, dict[str, Any]]]
  ) -> None:
    await upsert_settings(session, company, user.id, fiscal_year_start_month=1)
    tjanst = await insert_typed_article(session, company, user.id, "tjanst")
    vara = await insert_typed_article(session, company, user.id, "vara")
    own = await insert_typed_article(session, company, user.id, "tjanst", "3011")
    await insert_account(session, company, user.id, "3011")
    await insert_account(session, company, user.id, "3041", "Försäljning tjänster", 0.25)
    await insert_account(session, company, user.id, "3051", "Försäljning varor 25 % moms")
    await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number = '3042'"), {"c": company})
    await book_sales(session, company, "3041", "12500.00", "2026-03-01")
    statements.clear()

    result = ok(
      await build(
        session,
        company,
        user,
        make_customer(),
        {
          **BASE_HEADER,
          "items": [
            tjanst_row(tjanst),
            # 3051 is active and classified, but the company never credited it: keep the default.
            tjanst_row(vara),
            # No 3042 in the chart: keep the default.
            tjanst_row(tjanst, vat_rate=12),
            tjanst_row(own, revenue_account="3011"),
            line("Fri rad", 1, "st", 100, 25),
          ],
        },
      )
    )

    assert [item["revenue_account"] for item in result.items] == ["3041", None, None, "3011", None]
    # The chart is read for the accounts the lines ask for, the history for those that pass the chart.
    assert [params["a"] for params in reads(statements, "chart_of_accounts")] == [["3011"], ["3041", "3051", "3042"]]
    history = reads(statements, "ledger_account_days")
    assert [(params["a"], params["from"], params["to"]) for params in history] == [(["3041", "3051"], "2025-01-01", "2026-12-31")]

  async def _typed(self, session: AsyncSession, company: UUID, user: User, tjanst_rate: float = 0.25) -> tuple[str, str]:
    await upsert_settings(session, company, user.id, fiscal_year_start_month=1)
    await insert_account(session, company, user.id, "3041", "Försäljning tjänster", tjanst_rate)
    await insert_account(session, company, user.id, "3051", "Försäljning varor", 0.25)
    return await insert_typed_article(session, company, user.id, "tjanst"), await insert_typed_article(session, company, user.id, "vara")

  async def _accounts(self, session: AsyncSession, company: UUID, user: User, *articles: str) -> list[str | None]:
    result = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [tjanst_row(a) for a in articles]}))
    return [item["revenue_account"] for item in result.items]

  async def test_keeps_3001_3003_when_the_company_has_no_booking_history_at_all(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert await self._accounts(session, company, user, *await self._typed(session, company, user)) == [None, None]

  async def test_keeps_3001_3003_for_an_active_account_the_company_does_not_use(self, session: AsyncSession, company: UUID, user: User) -> None:
    articles = await self._typed(session, company, user)
    # 3051 has sales; 3041 only carries a debit day (credit 0), which is no sale.
    await book_sales(session, company, "3051", "400", "2026-03-01")
    await book_sales(session, company, "3041", "0", "2026-03-01")
    assert await self._accounts(session, company, user, *articles) == [None, "3051"]

  async def test_keeps_3001_3003_and_reads_no_history_when_the_account_is_classified_at_another_vat_rate(
    self, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, dict[str, Any]]]
  ) -> None:
    # 12 % on the 25 % slot.
    tjanst, _vara = await self._typed(session, company, user, tjanst_rate=0.12)
    assert await self._accounts(session, company, user, tjanst) == [None]
    assert reads(statements, "ledger_account_days") == []

  async def test_reads_the_history_over_the_companys_rakenskapsar_of_the_invoice_date_and_the_one_before(
    self, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, dict[str, Any]]]
  ) -> None:
    tjanst, _vara = await self._typed(session, company, user)
    # Brutet räkenskapsår: 2024-07-01 to 2026-06-30, both ends included and nothing outside them.
    await upsert_settings(session, company, user.id, fiscal_year_start_month=7)
    for outside in ("2024-06-30", "2026-07-01"):
      await book_sales(session, company, "3041", "100", outside)
    assert await self._accounts(session, company, user, tjanst) == [None]
    await book_sales(session, company, "3041", "100", "2024-07-01")
    assert await self._accounts(session, company, user, tjanst) == ["3041"]
    history = reads(statements, "ledger_account_days")[-1]
    assert (history["from"], history["to"]) == ("2024-07-01", "2026-06-30")

  async def test_fails_the_write_on_a_history_read_error_instead_of_guessing(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tjanst, _vara = await self._typed(session, company, user)
    with failing_reads(session, monkeypatch, "ledger_account_days"):
      result = await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [tjanst_row(tjanst)]})
    assert result.ok is False
    assert result.db_error is not None

  async def test_reads_no_chart_or_history_rows_when_no_article_derives_its_account(
    self, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, dict[str, Any]]]
  ) -> None:
    own = await insert_typed_article(session, company, user.id, "tjanst", "3011")
    await insert_account(session, company, user.id, "3011")
    statements.clear()
    result = ok(await build(session, company, user, make_customer(), {**BASE_HEADER, "items": [tjanst_row(own, revenue_account="3011")]}))
    assert result.items[0]["revenue_account"] == "3011"
    # Only the explicit-override check reads the chart.
    assert [params["a"] for params in reads(statements, "chart_of_accounts")] == [["3011"]]
    assert reads(statements, "ledger_account_days") == []
