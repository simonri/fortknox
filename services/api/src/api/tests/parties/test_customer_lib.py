"""Ports of the src/lib/customers tests that run server-side:

- personal-number-shape.test.ts (23, src/lib/invariants)
- mask-personal-number.test.ts (11)
- protect-personal-number.test.ts (20)
- delete-guard.test.ts (7)
- default-payment-terms.test.ts (7)

(The browser copies of personal-number-shape and mask-personal-number carry the same suites as vitest in
apps/web/src/lib/customers.) Every personal-shaped fixture is synthetic.
"""

from datetime import UTC, date, datetime
from uuid import UUID

import pytest
from api.common.js_regex import js_re
from api.customers.default_payment_terms import resolve_default_payment_terms
from api.customers.delete_guard import CustomerDependents, check_customer_deletable, customer_delete_blocker
from api.customers.mask_personal_number import (
  PERSONAL_NUMBER_INPUT_RE,
  PERSONAL_NUMBER_PLAINTEXT_RE,
  UNDECRYPTABLE_PERSONAL_NUMBER_MASK,
  agent_customer_identifiers,
  customer_list_identifier,
  is_masked_personal_number,
  mask_customer_personal_number,
)
from api.customers.personal_number_shape import (
  REDACTED_PERSONNUMMER,
  expand_personnummer_to_12,
  is_org_number_refused_on_individual,
  is_personal_number_org_number_disallowed,
  looks_like_swedish_personal_number,
  mask_personnummer,
  normalize_rerouted_personal_number,
  org_number_holds_personal_number,
  org_number_is_personal_identifier,
  personal_number_digits,
  vat_number_holds_personal_number,
)
from api.customers.protect_personal_number import (
  encrypt_customer_personal_number,
  mask_customer_row,
  mask_embedded_customer,
  mask_stored_customer_personal_number,
  reveal_stored_customer_personal_number,
)
from api.models.user import User
from api.tests.parties.conftest import insert_customer, insert_row
from api.tests.parties.owner_fakes import encrypt_personnummer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PLAINTEXT = js_re(PERSONAL_NUMBER_PLAINTEXT_RE)
INPUT = js_re(PERSONAL_NUMBER_INPUT_RE)


class TestLooksLikeSwedishPersonalNumber:
  def test_recognizes_a_10_digit_personnummer_with_and_without_separator(self) -> None:
    assert looks_like_swedish_personal_number("900101-1234")
    assert looks_like_swedish_personal_number("9001011234")
    assert looks_like_swedish_personal_number("900101+1234")

  def test_recognizes_a_12_digit_personnummer_for_all_personal_centuries(self) -> None:
    for value in ("19900101-1234", "199001011234", "200412241234", "189912311234"):
      assert looks_like_swedish_personal_number(value)

  def test_recognizes_a_samordningsnummer(self) -> None:
    assert looks_like_swedish_personal_number("19900161-1234")
    assert looks_like_swedish_personal_number("900191-1234")

  def test_rejects_legal_entity_organisationsnummer(self) -> None:
    for value in ("556677-8899", "5566778899", "212000-0142", "165566778899", "16556677-8899"):
      assert not looks_like_swedish_personal_number(value)

  def test_rejects_values_that_are_neither_shape(self) -> None:
    for value in ("", "SE556677889901", "12345", "19901301-1234", "19900145-1234", "19900199-1234", "179001011234", "************"):
      assert not looks_like_swedish_personal_number(value)


class TestIsPersonalNumberOrgNumberDisallowed:
  def test_refuses_a_personnummer_shaped_org_number_only_on_the_foreign_business_types(self) -> None:
    assert is_personal_number_org_number_disallowed("eu_business", "19900101-1234")
    assert is_personal_number_org_number_disallowed("non_eu_business", "9001011234")

  def test_accepts_one_on_a_swedish_business(self) -> None:
    for value in ("19900101-1234", "900101-1234", "19900161-1234"):
      assert not is_personal_number_org_number_disallowed("swedish_business", value)

  def test_never_fires_on_an_individual(self) -> None:
    assert not is_personal_number_org_number_disallowed("individual", "19900101-1234")

  def test_ignores_legal_entity_org_numbers_empty_values_and_unknown_types(self) -> None:
    for value in ("556677-8899", "", "   ", None):
      assert not is_personal_number_org_number_disallowed("eu_business", value)
    assert not is_personal_number_org_number_disallowed(None, "19900101-1234")


class TestOrgNumberIsPersonalIdentifier:
  def test_is_true_for_an_enskild_firma_org_number_in_every_written_form(self) -> None:
    # '+' marks someone over a hundred; a samordningsnummer's day is offset by 60.
    for value in ("19900101-1234", "9001011234", "900101-1234", "900101+1234", "19900161-1234"):
      assert org_number_is_personal_identifier(value)

  def test_is_true_without_a_valid_check_digit(self) -> None:
    assert org_number_is_personal_identifier("900101-1239")
    assert org_number_is_personal_identifier("900101-1235")

  def test_is_true_whatever_row_type_holds_it_legacy_foreign_business_rows_included(self) -> None:
    assert org_number_is_personal_identifier("199001011234")

  def test_is_false_for_a_legal_person_whose_month_position_is_20_or_more(self) -> None:
    for value in ("556677-8899", "5566778899", "802233-4455", "969712-3456", "165566778899"):
      assert not org_number_is_personal_identifier(value)

  def test_is_false_for_a_date_that_cannot_be_a_birth_date_and_for_foreign_numbers(self) -> None:
    for value in ("901301-1234", "900100-1234", "923609016", "12345678", "CHE-123.456.789"):
      assert not org_number_is_personal_identifier(value)

  def test_is_false_for_empty_values(self) -> None:
    for value in ("", "  ", None):
      assert not org_number_is_personal_identifier(value)


class TestVatNumberHoldsPersonalNumber:
  def test_is_true_for_an_enskild_firmas_vat_number_which_carries_the_owners_personnummer(self) -> None:
    assert vat_number_holds_personal_number("SE900101123401")
    assert vat_number_holds_personal_number("se 900101-1234 01")

  def test_is_false_for_a_companys_vat_number_a_foreign_one_and_empty_values(self) -> None:
    # SE9001011234 is not the SE...01 shape at all.
    for value in ("SE556677889901", "DK12345678", "SE9001011234", "", None):
      assert not vat_number_holds_personal_number(value)


class TestOrgNumberHoldsPersonalNumber:
  def test_is_true_only_for_an_individual_whose_org_number_has_personnummer_shape(self) -> None:
    for value in ("19900101-1234", "9001011234", "19900101 1234"):
      assert org_number_holds_personal_number("individual", value)

  def test_is_false_for_business_types_legal_entity_org_numbers_and_empty_values(self) -> None:
    assert not org_number_holds_personal_number("swedish_business", "19900101-1234")
    for value in ("556677-8899", "", "   ", None):
      assert not org_number_holds_personal_number("individual", value)
    assert not org_number_holds_personal_number(None, "19900101-1234")


class TestIsOrgNumberRefusedOnIndividual:
  def test_refuses_a_legal_entity_or_unrecognised_org_number_on_an_individual(self) -> None:
    assert is_org_number_refused_on_individual("individual", "556677-8899")
    assert is_org_number_refused_on_individual("individual", "HRB 12345")

  def test_passes_a_personnummer_an_empty_value_and_every_business_type(self) -> None:
    for value in ("19900101-1234", "", "   ", None):
      assert not is_org_number_refused_on_individual("individual", value)
    assert not is_org_number_refused_on_individual("swedish_business", "556677-8899")
    assert not is_org_number_refused_on_individual(None, "556677-8899")


class TestExpandAndMaskPersonnummer:
  """No case of personal-number-shape.test.ts: upstream covers these two through their callers."""

  def test_infers_the_century_from_the_swedish_calendar_day(self) -> None:
    # 23:30 UTC on New Year's Eve is already 2027 in Stockholm.
    new_year_night = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    assert expand_personnummer_to_12("270101-1234", new_year_night) == "202701011234"
    assert expand_personnummer_to_12("270102-1234", new_year_night) == "192701021234"
    assert expand_personnummer_to_12("900101+1234", new_year_night) == "189001011234"
    # The samordningsnummer's day keeps its offset in the result.
    assert expand_personnummer_to_12("270161-1234", new_year_night) == "202701611234"

  def test_passes_twelve_digits_through_and_refuses_other_shapes(self) -> None:
    assert expand_personnummer_to_12(" 19900101-1234 ") == "199001011234"
    assert expand_personnummer_to_12("12345") is None

  def test_hides_the_last_four_digits_and_redacts_other_lengths_whole(self) -> None:
    assert mask_personnummer("19900101-1234") == "19900101-XXXX"
    assert mask_personnummer("900101+1234") == "900101-XXXX"
    for value in ("9001011", "", None):
      assert mask_personnummer(value) == REDACTED_PERSONNUMMER


class TestNormalizeAndDigits:
  def test_drops_whitespace_but_keeps_the_separator(self) -> None:
    assert normalize_rerouted_personal_number("19900101 1234") == "199001011234"
    assert normalize_rerouted_personal_number(" 19900101-1234 ") == "19900101-1234"
    assert normalize_rerouted_personal_number("900101+1234") == "900101+1234"

  def test_compares_across_written_forms_by_digits_only(self) -> None:
    assert personal_number_digits("19900101-1234") == "199001011234"
    assert personal_number_digits("19900101-1234") == personal_number_digits("199001011234")
    assert personal_number_digits("900101-1234") != personal_number_digits("19900101-1234")


class TestCustomerListIdentifier:
  def test_shows_org_number_for_business_rows(self) -> None:
    assert customer_list_identifier({"customer_type": "swedish_business", "org_number": "556677-8899"}) == "556677-8899"
    assert customer_list_identifier({"customer_type": "swedish_business", "org_number": None}) == ""

  def test_shows_the_masked_personal_number_for_individual_rows(self) -> None:
    assert customer_list_identifier({"customer_type": "individual", "personal_number": "********-1234"}) == "********-1234"
    assert customer_list_identifier({"customer_type": "individual", "personal_number": "19900101-1234"}) == "********-1234"
    assert (
      customer_list_identifier({"customer_type": "individual", "personal_number": UNDECRYPTABLE_PERSONAL_NUMBER_MASK}) == UNDECRYPTABLE_PERSONAL_NUMBER_MASK
    )

  def test_masks_the_org_number_of_an_enskild_firma(self) -> None:
    assert customer_list_identifier({"customer_type": "swedish_business", "org_number": "19900101-1234"}) == "********-1234"
    assert customer_list_identifier({"customer_type": "swedish_business", "org_number": "9001011234"}) == "********-1234"

  def test_masks_a_legacy_foreign_business_row_that_carries_a_personnummer_in_org_number(self) -> None:
    assert customer_list_identifier({"customer_type": "eu_business", "org_number": "19900101-1234"}) == "********-1234"
    assert customer_list_identifier({"customer_type": "non_eu_business", "org_number": "199001011234"}) == "********-1234"

  def test_leaves_a_foreign_business_registration_number_alone(self) -> None:
    assert customer_list_identifier({"customer_type": "eu_business", "org_number": "923609016"}) == "923609016"

  def test_masks_a_legacy_individual_row_that_still_carries_its_personnummer_in_org_number(self) -> None:
    assert customer_list_identifier({"customer_type": "individual", "org_number": "19900101-1234", "personal_number": None}) == "********-1234"

  def test_leaves_a_non_personnummer_org_number_on_an_individual_visible(self) -> None:
    assert customer_list_identifier({"customer_type": "individual", "org_number": "CHE-123.456.789"}) == "CHE-123.456.789"
    assert customer_list_identifier({"customer_type": "individual"}) == ""


def test_personal_number_plaintext_re_accepts_the_four_written_forms_and_nothing_else() -> None:
  for value in ("900101-1234", "900101+1234", "19900101-1234", "9001011234", "199001011234"):
    assert PLAINTEXT.search(value)
  for value in ("********-1234", "********-????", "19900101 1234", "abc", "1234"):
    assert not PLAINTEXT.search(value)


class TestAgentCustomerIdentifiers:
  def test_masks_an_enskild_firmas_org_number_and_nulls_the_vat_number_built_on_it(self) -> None:
    assert agent_customer_identifiers(org_number="900101-1234", vat_number="SE900101123401", masked_personal_number=None) == {
      "org_number": None,
      "vat_number": None,
      "personal_number_masked": "********-1234",
    }

  def test_keeps_a_companys_org_and_vat_numbers(self) -> None:
    assert agent_customer_identifiers(org_number="556677-8899", vat_number="SE556677889901", masked_personal_number=None) == {
      "org_number": "556677-8899",
      "vat_number": "SE556677889901",
      "personal_number_masked": None,
    }

  def test_passes_an_individuals_already_masked_personal_number_through(self) -> None:
    assert agent_customer_identifiers(org_number=None, vat_number=None, masked_personal_number="********-1234") == {
      "org_number": None,
      "vat_number": None,
      "personal_number_masked": "********-1234",
    }


PERSONAL_NUMBER = "19900101-1234"
MASKED = "********-1234"
GARBAGE_HEX = "ab" * 40


class TestMaskStoredCustomerPersonalNumber:
  def test_decrypts_stored_ciphertext_and_returns_only_the_display_mask(self) -> None:
    assert mask_stored_customer_personal_number(encrypt_personnummer(PERSONAL_NUMBER)) == MASKED

  def test_masks_a_legacy_plaintext_value_without_attempting_a_decrypt(self) -> None:
    for value in ("19900101-1234", "900101-1234", "9001011234"):
      assert mask_stored_customer_personal_number(value) == MASKED

  def test_returns_null_for_empty_values(self) -> None:
    assert mask_stored_customer_personal_number(None) is None
    assert mask_stored_customer_personal_number("") is None

  def test_returns_the_placeholder_mask_instead_of_throwing_on_undecryptable_input(self) -> None:
    assert mask_stored_customer_personal_number(GARBAGE_HEX) == UNDECRYPTABLE_PERSONAL_NUMBER_MASK
    stored = encrypt_personnummer(PERSONAL_NUMBER)
    tampered = ("b" if stored[0] == "a" else "a") + stored[1:]
    assert mask_stored_customer_personal_number(tampered) == UNDECRYPTABLE_PERSONAL_NUMBER_MASK
    assert mask_stored_customer_personal_number("not-a-ciphertext") == UNDECRYPTABLE_PERSONAL_NUMBER_MASK

  def test_placeholder_mask_carries_no_digits_and_is_never_a_personnummer(self) -> None:
    assert not js_re(r"\d").search(UNDECRYPTABLE_PERSONAL_NUMBER_MASK)
    assert not PLAINTEXT.search(UNDECRYPTABLE_PERSONAL_NUMBER_MASK)

  def test_recognizes_the_placeholder_as_a_mask_so_a_round_trip_means_unchanged(self) -> None:
    assert is_masked_personal_number(UNDECRYPTABLE_PERSONAL_NUMBER_MASK)
    assert is_masked_personal_number(MASKED)
    assert INPUT.search(UNDECRYPTABLE_PERSONAL_NUMBER_MASK)
    assert INPUT.search(MASKED)

  def test_does_not_mistake_a_real_personnummer_for_a_mask(self) -> None:
    for plaintext in ("9001011234", "900101-1234", "199001011234", "19900101-1234"):
      assert not is_masked_personal_number(plaintext)
      assert INPUT.search(plaintext)
    for value in (None, "", "********-12345", "****-1234"):
      assert not is_masked_personal_number(value)
    assert not INPUT.search("not-a-personal-number")


class TestMaskCustomerPersonalNumber:
  def test_is_idempotent_so_masking_an_already_masked_api_value_is_safe(self) -> None:
    assert mask_customer_personal_number(MASKED) == MASKED
    assert mask_customer_personal_number(UNDECRYPTABLE_PERSONAL_NUMBER_MASK) == UNDECRYPTABLE_PERSONAL_NUMBER_MASK

  def test_still_masks_a_plaintext_personnummer_down_to_the_last_four_digits(self) -> None:
    assert mask_customer_personal_number("19900101-1234") == MASKED
    assert mask_customer_personal_number(None) is None


class TestRevealStoredCustomerPersonalNumber:
  def test_returns_the_full_personnummer_for_stored_ciphertext(self) -> None:
    assert reveal_stored_customer_personal_number(encrypt_personnummer(PERSONAL_NUMBER)) == PERSONAL_NUMBER

  def test_passes_a_legacy_plaintext_row_through_unchanged(self) -> None:
    assert reveal_stored_customer_personal_number("900101-1234") == "900101-1234"

  def test_returns_null_when_nothing_is_stored(self) -> None:
    assert reveal_stored_customer_personal_number(None) is None
    assert reveal_stored_customer_personal_number("") is None

  def test_throws_on_an_undecryptable_value_rather_than_inventing_a_number(self) -> None:
    with pytest.raises(Exception):  # noqa: B017 - any decrypt failure
      reveal_stored_customer_personal_number(GARBAGE_HEX)


class TestMaskEmbeddedCustomer:
  def test_masks_the_personnummer_on_an_embedded_customer_join(self) -> None:
    invoice = {"id": "i1", "total": 1250, "customer": {"id": "c1", "name": "Anna Andersson", "personal_number": encrypt_personnummer(PERSONAL_NUMBER)}}
    masked = mask_embedded_customer(invoice)
    assert masked["customer"]["personal_number"] == MASKED
    assert (masked["id"], masked["total"], masked["customer"]["name"]) == ("i1", 1250, "Anna Andersson")

  def test_leaves_rows_without_an_embedded_customer_alone(self) -> None:
    assert mask_embedded_customer({"id": "i1", "customer": None}) == {"id": "i1", "customer": None}
    assert mask_embedded_customer({"id": "i1"}) == {"id": "i1"}
    assert mask_embedded_customer(None) is None


class TestMaskCustomerRow:
  def test_replaces_the_stored_value_with_the_mask_and_leaves_other_fields_alone(self) -> None:
    row = {"id": "c1", "name": "Anna Andersson", "personal_number": encrypt_personnummer(PERSONAL_NUMBER)}
    assert mask_customer_row(row) == {"id": "c1", "name": "Anna Andersson", "personal_number": MASKED}

  def test_never_throws_on_a_corrupt_row(self) -> None:
    assert mask_customer_row({"id": "c1", "name": "Anna Andersson", "personal_number": GARBAGE_HEX})["personal_number"] == UNDECRYPTABLE_PERSONAL_NUMBER_MASK

  def test_passes_through_rows_without_a_personal_number(self) -> None:
    assert mask_customer_row({"id": "c1", "personal_number": None})["personal_number"] is None
    assert mask_customer_row({"id": "c1"})["personal_number"] is None


class TestEncryptCustomerPersonalNumber:
  def test_round_trips_through_the_mask_helper(self) -> None:
    stored = encrypt_customer_personal_number(PERSONAL_NUMBER)
    assert stored is not None and stored != PERSONAL_NUMBER
    assert mask_stored_customer_personal_number(stored) == MASKED

  def test_maps_empty_input_to_null(self) -> None:
    assert encrypt_customer_personal_number(None) is None
    assert encrypt_customer_personal_number("") is None


NONE = CustomerDependents(issued_invoices=0, draft_invoices=0, sales_orders=0, recurring_invoice_schedules=0)


def dependents(**counts: int) -> CustomerDependents:
  return CustomerDependents(**{**NONE.to_dict(), **counts})


class TestCustomerDeleteBlocker:
  def test_lets_a_customer_nothing_points_at_go(self) -> None:
    assert customer_delete_blocker(NONE) is None

  def test_refuses_for_an_unnumbered_draft(self) -> None:
    assert customer_delete_blocker(dependents(draft_invoices=1)) == "CUSTOMER_HAS_DRAFT_INVOICES"

  def test_names_the_issued_invoices_first(self) -> None:
    assert customer_delete_blocker(dependents(issued_invoices=1, draft_invoices=3, sales_orders=2)) == "CUSTOMER_HAS_ISSUED_INVOICES"

  def test_refuses_for_sales_orders_and_recurring_invoices_once_no_invoice_is_in_the_way(self) -> None:
    assert customer_delete_blocker(dependents(sales_orders=1, recurring_invoice_schedules=1)) == "CUSTOMER_HAS_SALES_ORDERS"
    assert customer_delete_blocker(dependents(recurring_invoice_schedules=1)) == "CUSTOMER_HAS_RECURRING_INVOICES"


@pytest.mark.asyncio
class TestCheckCustomerDeletable:
  async def test_counts_each_dependent_table_for_this_customer_and_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    other = await insert_customer(session, company, user.id, name="Annan AB")
    base = {"user_id": user.id, "company_id": company, "invoice_date": date(2026, 3, 1), "due_date": date(2026, 3, 31), "status": "draft"}
    await insert_row(session, "invoices", {**base, "customer_id": customer})
    await insert_row(session, "invoices", {**base, "customer_id": customer})
    # Another customer's invoices, and a numbered draft of theirs, do not count.
    await insert_row(session, "invoices", {**base, "customer_id": other, "invoice_number": "F1"})
    result = await check_customer_deletable(session, company, customer)
    assert result.to_dict() == {
      "deletable": False,
      "code": "CUSTOMER_HAS_DRAFT_INVOICES",
      "dependents": {"issued_invoices": 0, "draft_invoices": 2, "sales_orders": 0, "recurring_invoice_schedules": 0},
    }
    # Issued = left draft, or numbered (a numbered draft is makulerad, kept).
    assert (await check_customer_deletable(session, company, other)).code == "CUSTOMER_HAS_ISSUED_INVOICES"

  async def test_is_deletable_when_every_count_is_zero(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    assert (await check_customer_deletable(session, company, customer)).to_dict() == {"deletable": True, "dependents": NONE.to_dict()}

  async def test_throws_when_a_count_fails_instead_of_deleting_on_a_guess(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    await session.execute(text("ALTER TABLE sales_orders RENAME TO sales_orders_gone"))
    with pytest.raises(Exception, match="sales_orders"):
      await check_customer_deletable(session, company, customer)


@pytest.mark.asyncio
class TestResolveDefaultPaymentTerms:
  async def test_returns_the_provided_value_without_touching_settings(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_settings SET invoice_default_days = 10 WHERE company_id = :c"), {"c": company})
    assert await resolve_default_payment_terms(session, company, 14) == 14

  async def test_keeps_an_explicit_0_without_touching_settings(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_settings SET invoice_default_days = 10 WHERE company_id = :c"), {"c": company})
    assert await resolve_default_payment_terms(session, company, 0) == 0

  async def test_falls_back_for_a_negative_or_non_integer_provided_value(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_settings SET invoice_default_days = 10 WHERE company_id = :c"), {"c": company})
    for provided in (-1, 2.5, float("nan")):
      assert await resolve_default_payment_terms(session, company, provided) == 10

  async def test_falls_back_to_company_settings_invoice_default_days_when_nothing_is_provided(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_settings SET invoice_default_days = 10 WHERE company_id = :c"), {"c": company})
    assert await resolve_default_payment_terms(session, company, None) == 10

  async def test_falls_back_to_30_when_the_company_has_no_setting(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_settings SET invoice_default_days = NULL WHERE company_id = :c"), {"c": company})
    assert await resolve_default_payment_terms(session, company, None) == 30

  async def test_falls_back_to_30_when_the_settings_row_is_missing_entirely(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    assert await resolve_default_payment_terms(session, company, None) == 30

  async def test_ignores_a_non_positive_or_non_integer_stored_setting(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_settings SET invoice_default_days = 0 WHERE company_id = :c"), {"c": company})
    assert await resolve_default_payment_terms(session, company, None) == 30
    # The column is an integer, so the TS's 12.5 cannot be stored; a non-integer read is the same branch.
    await session.execute(text("ALTER TABLE company_settings ALTER COLUMN invoice_default_days TYPE numeric"))
    await session.execute(text("UPDATE company_settings SET invoice_default_days = 12.5 WHERE company_id = :c"), {"c": company})
    assert await resolve_default_payment_terms(session, company, None) == 30
