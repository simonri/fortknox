"""Ports of the customer personnummer and lifecycle route tests:

- src/app/api/customers/__tests__/personal-number.test.ts (30: personal_number on POST/PATCH, org_number rerouting,
  an org number on an individual, enskild firma)
- src/app/api/customers/__tests__/reveal-personal-number.test.ts (8: GET /customers/{id}/personal-number)
- src/app/api/customers/__tests__/vies-unavailable.test.ts (5: VIES re-validation on PATCH)
- src/app/api/customers/__tests__/delete.test.ts (7: DELETE /customers/{id} and the delete guard)
- src/app/api/customers/__tests__/list-archived.test.ts (2: GET /customers drops archived rows)
- src/app/api/customers/__tests__/viewer.test.ts (2: POST /customers write gate)

The TS captured the payload its Supabase mock received; here the stored row is read back. Encryption is salary's
encryptPersonnummer (the owner fake while salary is a stub).
"""

import re
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth import service as auth_service
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.parties.conftest import anonymous, as_viewer, insert_customer, insert_row, row
from api.tests.parties.owner_fakes import Vies, decrypt_personnummer, encrypt_personnummer
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Synthetic personnummer, never a real one.
PERSONAL_NUMBER = "19900101-1234"
MASKED = "********-1234"
UNDECRYPTABLE_MASK = "********-????"
CIPHERTEXT_SHAPE = re.compile(r"[0-9a-f]{76,255}")
OLD_PLAINTEXT_CHECK = re.compile(r"(\d{6}|\d{8})[-+]?\d{4}")
# Hex of the shape customers_personal_number_check accepts that is NOT valid ciphertext.
GARBAGE_HEX = "ab" * 40


async def customer_count(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM customers WHERE company_id = :c"), {"c": company})).scalar_one()


class TestPersonalNumberOnCustomerRoutes:
  async def test_returns_401_before_creating_a_customer_when_unauthenticated(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    res = await anonymous(app, "POST", "/customers", json={"name": "Anna Andersson", "customer_type": "individual"})
    assert res.status_code == 401
    assert await customer_count(session, company) == 0

  async def test_returns_400_for_an_invalid_personal_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Anna Andersson", "customer_type": "individual", "personal_number": "not-a-personal-number"})
    assert res.status_code == 400
    assert await customer_count(session, company) == 0

  async def test_stores_the_personal_number_when_creating_a_private_customer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Anna Andersson", "customer_type": "individual", "personal_number": PERSONAL_NUMBER})
    assert res.status_code == 200
    written = (await row(session, "customers", res.json()["data"]["id"]))["personal_number"]
    # Storable (Postgres accepts the ciphertext shape only) and still the customer's personnummer.
    assert CIPHERTEXT_SHAPE.fullmatch(written)
    assert not OLD_PLAINTEXT_CHECK.fullmatch(written)
    assert written != PERSONAL_NUMBER
    assert decrypt_personnummer(written) == PERSONAL_NUMBER
    # Read back masked: no read path returns the personnummer itself.
    assert res.json()["data"]["personal_number"] == MASKED

  async def test_updates_the_personal_number_for_an_existing_private_customer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual", personal_number=encrypt_personnummer("900101-1234"))
    res = await client.patch(f"/customers/{customer}", json={"personal_number": "900101-1234"})
    assert res.status_code == 200
    written = (await row(session, "customers", customer))["personal_number"]
    assert CIPHERTEXT_SHAPE.fullmatch(written)
    assert written != "900101-1234"
    assert decrypt_personnummer(written) == "900101-1234"
    assert res.json()["data"]["personal_number"] == MASKED

  async def test_keeps_the_stored_personal_number_when_the_masked_value_is_sent_back(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    stored = encrypt_personnummer(PERSONAL_NUMBER)
    customer = await insert_customer(session, company, user.id, customer_type="individual", name="Anna A", personal_number=stored)
    res = await client.patch(f"/customers/{customer}", json={"name": "Anna A", "personal_number": MASKED})
    assert res.status_code == 200
    # Neither stored literally nor cleared: the column is left untouched.
    assert (await row(session, "customers", customer))["personal_number"] == stored
    assert res.json()["data"]["personal_number"] == MASKED

  async def test_keeps_the_stored_value_when_the_undecryptable_placeholder_is_sent_back(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual", name="Anna Andersson", personal_number=GARBAGE_HEX)
    res = await client.patch(f"/customers/{customer}", json={"name": "Anna Andersson", "city": "Göteborg", "personal_number": UNDECRYPTABLE_MASK})
    assert res.status_code == 200
    stored = await row(session, "customers", customer)
    # The rest of the edit went through, and the unreadable ciphertext was neither stored over nor cleared.
    assert (stored["name"], stored["city"]) == ("Anna Andersson", "Göteborg")
    assert stored["personal_number"] == GARBAGE_HEX
    assert res.json()["data"]["personal_number"] == UNDECRYPTABLE_MASK

  async def test_replaces_an_undecryptable_value_when_the_user_types_a_real_personnummer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual", personal_number=GARBAGE_HEX)
    res = await client.patch(f"/customers/{customer}", json={"personal_number": PERSONAL_NUMBER})
    assert res.status_code == 200
    written = (await row(session, "customers", customer))["personal_number"]
    assert CIPHERTEXT_SHAPE.fullmatch(written)
    assert decrypt_personnummer(written) == PERSONAL_NUMBER

  async def test_rejects_the_undecryptable_placeholder_on_create(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Anna Andersson", "customer_type": "individual", "personal_number": UNDECRYPTABLE_MASK})
    assert res.status_code == 400
    assert await customer_count(session, company) == 0

  async def test_does_not_treat_a_masked_value_as_a_personal_number_on_a_corporate_customer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(
      session, company, user.id, customer_type="individual", name="Anna A", personal_number=encrypt_personnummer(PERSONAL_NUMBER)
    )
    # Switching type away from individual while echoing the mask clears the column and does not trip the
    # "not allowed for businesses" guard.
    res = await client.patch(f"/customers/{customer}", json={"customer_type": "swedish_business", "personal_number": MASKED})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["personal_number"] is None

  async def test_rejects_the_masked_value_on_create_where_there_is_nothing_to_preserve(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    res = await client.post("/customers", json={"name": "Anna Andersson", "customer_type": "individual", "personal_number": MASKED})
    assert res.status_code == 400
    assert await customer_count(session, company) == 0

  async def test_clears_the_personal_number_when_null_is_sent(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual", personal_number=encrypt_personnummer(PERSONAL_NUMBER))
    res = await client.patch(f"/customers/{customer}", json={"personal_number": None})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["personal_number"] is None

  async def test_does_not_change_the_personal_number_when_the_field_is_omitted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    stored = encrypt_personnummer(PERSONAL_NUMBER)
    customer = await insert_customer(session, company, user.id, customer_type="individual", name="Anna A", personal_number=stored)
    res = await client.patch(f"/customers/{customer}", json={"name": "Anna A"})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["personal_number"] == stored

  async def test_rejects_a_personal_number_for_a_corporate_customer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="swedish_business")
    res = await client.patch(f"/customers/{customer}", json={"personal_number": "900101-1234"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CUSTOMER_PERSONAL_NUMBER_NOT_ALLOWED"
    assert (await row(session, "customers", customer))["personal_number"] is None

  async def test_returns_404_when_the_customer_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(f"/customers/{uuid4()}", json={"personal_number": "900101-1234"})
    assert res.status_code == 404


class TestPersonnummerSubmittedAsOrgNumber:
  async def test_post_stores_it_encrypted_as_personal_number_and_leaves_org_number_empty(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    res = await client.post("/customers", json={"name": "Bertil Bengtsson", "customer_type": "individual", "org_number": PERSONAL_NUMBER})
    assert res.status_code == 200
    inserted = await row(session, "customers", res.json()["data"]["id"])
    assert inserted["org_number"] is None
    assert CIPHERTEXT_SHAPE.fullmatch(inserted["personal_number"])
    assert decrypt_personnummer(inserted["personal_number"]) == PERSONAL_NUMBER
    assert PERSONAL_NUMBER not in str(inserted)
    assert res.json()["data"]["personal_number"] == MASKED

  async def test_patch_stores_it_encrypted_as_personal_number_and_clears_org_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual")
    res = await client.patch(f"/customers/{customer}", json={"org_number": PERSONAL_NUMBER})
    assert res.status_code == 200
    updated = await row(session, "customers", customer)
    assert updated["org_number"] is None
    assert CIPHERTEXT_SHAPE.fullmatch(updated["personal_number"])
    assert decrypt_personnummer(updated["personal_number"]) == PERSONAL_NUMBER

  async def test_patch_refuses_an_org_number_that_is_a_different_personnummer_than_personal_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual")
    res = await client.patch(f"/customers/{customer}", json={"org_number": "19850505-5555", "personal_number": PERSONAL_NUMBER})
    assert res.status_code == 400
    assert "CUSTOMER_PERSONAL_NUMBER_CONFLICT" in res.text
    assert (await row(session, "customers", customer))["personal_number"] is None


class TestOrgNumberOnIndividual:
  """A privatperson has no org number: anything on an individual that is not its personnummer is refused, judged on
  the row as it will end up."""

  async def test_post_refuses_it_with_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Bertil Bengtsson", "customer_type": "individual", "org_number": "556677-8899"})
    assert res.status_code == 400
    assert await customer_count(session, company) == 0

  async def test_post_still_accepts_an_empty_org_number_on_an_individual(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Bertil Bengtsson", "customer_type": "individual", "org_number": ""})
    assert res.status_code == 200

  async def test_patch_refuses_it_on_a_stored_individual(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual")
    res = await client.patch(f"/customers/{customer}", json={"org_number": "556677-8899"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CUSTOMER_ORG_NUMBER_ON_INDIVIDUAL"
    assert (await row(session, "customers", customer))["org_number"] is None

  async def test_patch_refuses_a_type_change_to_individual_that_would_keep_a_stored_org_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, org_number="556677-8899")
    res = await client.patch(f"/customers/{customer}", json={"customer_type": "individual"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CUSTOMER_ORG_NUMBER_ON_INDIVIDUAL"
    assert (await row(session, "customers", customer))["customer_type"] == "swedish_business"

  async def test_patch_allows_that_type_change_when_the_same_body_clears_org_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, org_number="556677-8899")
    res = await client.patch(f"/customers/{customer}", json={"customer_type": "individual", "org_number": ""})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["org_number"] == ""

  async def test_patch_moves_a_stored_personnummer_into_personal_number_on_a_type_change_to_individual(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, org_number=PERSONAL_NUMBER)
    res = await client.patch(f"/customers/{customer}", json={"customer_type": "individual"})
    assert res.status_code == 200
    updated = await row(session, "customers", customer)
    assert updated["org_number"] is None
    assert CIPHERTEXT_SHAPE.fullmatch(updated["personal_number"])
    assert decrypt_personnummer(updated["personal_number"]) == PERSONAL_NUMBER

  async def test_patch_leaves_a_legacy_row_alone_when_neither_org_number_nor_customer_type_is_in_the_body(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # customers_individual_no_org_number refuses such a row now; a legacy one predates it.
    await session.execute(text("ALTER TABLE customers DROP CONSTRAINT IF EXISTS customers_individual_no_org_number"))
    customer = await insert_customer(session, company, user.id, customer_type="individual", org_number="556677-8899")
    res = await client.patch(f"/customers/{customer}", json={"email": "new@example.test"})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["org_number"] == "556677-8899"


class TestEnskildFirma:
  async def test_post_accepts_it_on_swedish_business_and_keeps_it_in_org_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Bertil Bengtsson Bygg", "customer_type": "swedish_business", "org_number": PERSONAL_NUMBER})
    assert res.status_code == 200
    inserted = await row(session, "customers", res.json()["data"]["id"])
    assert inserted["org_number"] == PERSONAL_NUMBER
    assert inserted["personal_number"] is None

  async def test_post_still_refuses_it_on_eu_business_which_cannot_have_one(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Auslandsfirma GmbH", "customer_type": "eu_business", "country": "DE", "org_number": PERSONAL_NUMBER})
    assert res.status_code == 400
    assert await customer_count(session, company) == 0

  async def test_patch_accepts_it_on_a_stored_swedish_business_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, org_number=PERSONAL_NUMBER)
    res = await client.patch(f"/customers/{customer}", json={"org_number": PERSONAL_NUMBER})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["org_number"] == PERSONAL_NUMBER

  async def test_patch_refuses_a_type_change_that_would_move_a_stored_personnummer_to_a_foreign_type(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, org_number=PERSONAL_NUMBER)
    res = await client.patch(f"/customers/{customer}", json={"customer_type": "eu_business"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CUSTOMER_ORG_NUMBER_IS_PERSONAL"
    assert (await row(session, "customers", customer))["customer_type"] == "swedish_business"

  async def test_patch_allows_that_type_change_when_the_same_body_clears_org_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, org_number=PERSONAL_NUMBER)
    res = await client.patch(f"/customers/{customer}", json={"customer_type": "eu_business", "country": "DE", "org_number": ""})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["org_number"] == ""

  async def test_patch_still_refuses_it_on_a_stored_non_eu_business_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="non_eu_business", country="US")
    res = await client.patch(f"/customers/{customer}", json={"org_number": PERSONAL_NUMBER})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CUSTOMER_ORG_NUMBER_IS_PERSONAL"
    assert (await row(session, "customers", customer))["org_number"] is None


class TestRevealPersonalNumber:
  async def test_returns_403_for_a_viewer_who_keeps_seeing_the_mask(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual", personal_number=encrypt_personnummer(PERSONAL_NUMBER))
    await as_viewer(session, company, user)
    res = await client.get(f"/customers/{customer}/personal-number")
    assert res.status_code == 403
    assert PERSONAL_NUMBER not in res.text

  async def test_returns_401_when_unauthenticated_before_touching_the_row(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"/customers/{uuid4()}/personal-number")).status_code == 401

  async def test_returns_the_full_personnummer_for_a_stored_ciphertext(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual", personal_number=encrypt_personnummer(PERSONAL_NUMBER))
    res = await client.get(f"/customers/{customer}/personal-number")
    assert res.status_code == 200
    assert res.json()["data"]["personal_number"] == PERSONAL_NUMBER

  async def test_returns_a_legacy_plaintext_value_unchanged(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # customers_personal_number_check refuses plaintext now; a legacy row predates it.
    customer = await insert_customer(session, company, user.id, customer_type="individual")
    await session.execute(text("ALTER TABLE customers DROP CONSTRAINT customers_personal_number_check"))
    await session.execute(text("UPDATE customers SET personal_number = '900101-1234' WHERE id = :id"), {"id": customer})
    res = await client.get(f"/customers/{customer}/personal-number")
    assert res.status_code == 200
    assert res.json()["data"]["personal_number"] == "900101-1234"

  async def test_returns_404_when_the_customer_does_not_exist_in_the_active_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(f"/customers/{uuid4()}/personal-number")).status_code == 404

  async def test_returns_404_when_the_customer_has_no_stored_personnummer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual")
    res = await client.get(f"/customers/{customer}/personal-number")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CUSTOMER_NO_PERSONAL_NUMBER"

  async def test_answers_with_a_specific_code_not_a_500_when_the_value_cannot_be_decrypted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual", personal_number=GARBAGE_HEX)
    res = await client.get(f"/customers/{customer}/personal-number")
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "CUSTOMER_PERSONAL_NUMBER_UNREADABLE"

  async def test_never_leaks_the_stored_ciphertext_whatever_the_outcome(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    stored = encrypt_personnummer(PERSONAL_NUMBER)
    customer = await insert_customer(session, company, user.id, customer_type="individual", personal_number=stored)
    assert stored not in (await client.get(f"/customers/{customer}/personal-number")).text


STORED_VAT = "FR40303265045"
UNAVAILABLE = {"valid": False, "unavailable": True, "error": "VAT validation service unavailable. Please try again later."}


class TestViesRevalidation:
  async def eu_customer(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    return await insert_customer(
      session,
      company,
      user.id,
      customer_type="eu_business",
      country="FR",
      vat_number=STORED_VAT,
      vat_number_validated=True,
      vat_number_validated_at=date(2026, 1, 1),
    )

  async def validation(self, session: AsyncSession, customer: UUID) -> tuple[Any, Any]:
    stored = await row(session, "customers", customer)
    return stored["vat_number_validated"], stored["vat_number_validated_at"]

  async def test_keeps_the_earlier_validation_when_vies_is_unavailable_and_the_number_is_unchanged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, vies: Vies
  ) -> None:
    customer = await self.eu_customer(session, company, user)
    before = await self.validation(session, customer)
    vies.result = UNAVAILABLE
    res = await client.patch(f"/customers/{customer}", json={"vat_number": STORED_VAT})
    assert res.status_code == 200
    assert vies.calls == [STORED_VAT]
    assert await self.validation(session, customer) == before

  async def test_marks_a_changed_number_unverified_when_vies_is_unavailable(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, vies: Vies
  ) -> None:
    customer = await self.eu_customer(session, company, user)
    vies.result = UNAVAILABLE
    res = await client.patch(f"/customers/{customer}", json={"vat_number": "FR12345678901"})
    assert res.status_code == 200
    assert await self.validation(session, customer) == (False, None)

  async def test_clears_the_flag_on_a_definitive_invalid_verdict(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, vies: Vies
  ) -> None:
    customer = await self.eu_customer(session, company, user)
    vies.result = {"valid": False}
    res = await client.patch(f"/customers/{customer}", json={"vat_number": STORED_VAT})
    assert res.status_code == 200
    assert await self.validation(session, customer) == (False, None)

  async def test_stamps_the_flag_on_a_valid_verdict(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, vies: Vies) -> None:
    customer = await self.eu_customer(session, company, user)
    vies.result = {"valid": True, "vat_number": STORED_VAT}
    res = await client.patch(f"/customers/{customer}", json={"vat_number": STORED_VAT})
    assert res.status_code == 200
    validated, at = await self.validation(session, customer)
    assert validated is True
    assert at is not None and at.year >= 2026 and at.date() != date(2026, 1, 1)
    assert isinstance(res.json()["data"]["vat_number_validated_at"], str)

  async def test_re_derives_the_customer_open_drafts_after_the_save(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, vies: Vies, synced_drafts: list[str]
  ) -> None:
    customer = await self.eu_customer(session, company, user)
    vies.result = {"valid": True, "vat_number": STORED_VAT}
    res = await client.patch(f"/customers/{customer}", json={"vat_number": STORED_VAT})
    assert res.status_code == 200
    assert synced_drafts == [f"{company}:{customer}"]


async def add_dependents(
  session: AsyncSession, company: UUID, user: User, customer: UUID, *, issued: int = 0, drafts: int = 0, orders: int = 0, schedules: int = 0
) -> None:
  base = {"user_id": user.id, "company_id": company, "customer_id": customer, "invoice_date": date(2026, 3, 1), "due_date": date(2026, 3, 31)}
  for i in range(issued):
    await insert_row(session, "invoices", {**base, "status": "sent", "invoice_number": f"F{i + 1}"})
  for _ in range(drafts):
    await insert_row(session, "invoices", {**base, "status": "draft"})
  for _ in range(orders):
    await insert_row(session, "sales_orders", {"user_id": user.id, "company_id": company, "customer_id": customer})
  for _ in range(schedules):
    await insert_row(
      session,
      "recurring_invoice_schedules",
      {"user_id": user.id, "company_id": company, "customer_id": customer, "name": "Månadsavgift", "day_of_month": 1, "next_run_date": date(2026, 4, 1)},
    )


class TestDeleteCustomer:
  async def test_returns_401_when_unauthenticated_before_counting_or_deleting_anything(
    self, app: FastAPI, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    assert (await anonymous(app, "DELETE", f"/customers/{customer}")).status_code == 401
    assert await customer_count(session, company) == 1

  async def test_refuses_a_customer_with_a_draft_invoice_and_tells_the_user_to_delete_the_draft_first(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    await add_dependents(session, company, user, customer, drafts=1)
    res = await client.delete(f"/customers/{customer}")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "CUSTOMER_HAS_DRAFT_INVOICES"
    assert error["message"] == "Kunden har fakturautkast. Ta bort utkasten först, sedan kan kunden tas bort."
    assert {k: error["details"]["dependents"][k] for k in ("draft_invoices", "issued_invoices")} == {"draft_invoices": 1, "issued_invoices": 0}
    assert await customer_count(session, company) == 1

  async def test_refuses_a_customer_with_a_sent_invoice_which_keeps_the_customer_for_good(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    await add_dependents(session, company, user, customer, issued=1, drafts=2)
    res = await client.delete(f"/customers/{customer}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CUSTOMER_HAS_ISSUED_INVOICES"
    assert "sju år" in res.json()["error"]["message"]
    assert await customer_count(session, company) == 1

  async def test_refuses_a_customer_with_a_sales_order_or_a_recurring_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    with_order = await insert_customer(session, company, user.id, name="Order AB")
    await add_dependents(session, company, user, with_order, orders=1)
    res = await client.delete(f"/customers/{with_order}")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "CUSTOMER_HAS_SALES_ORDERS")
    with_schedule = await insert_customer(session, company, user.id, name="Abonnemang AB")
    await add_dependents(session, company, user, with_schedule, schedules=1)
    res = await client.delete(f"/customers/{with_schedule}")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "CUSTOMER_HAS_RECURRING_INVOICES")
    assert await customer_count(session, company) == 2

  async def test_deletes_a_customer_nothing_points_at(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    other_company_customer = await insert_customer(session, await insert_company(session, user.id, name="Other AB"), user.id)
    res = await client.delete(f"/customers/{customer}")
    assert res.status_code == 200
    assert res.json() == {"success": True}
    assert await customer_count(session, company) == 0
    # Scoped to the id and the company.
    assert (await session.execute(text("SELECT count(*) FROM customers WHERE id = :id"), {"id": other_company_customer})).scalar_one() == 1

  async def test_returns_404_when_no_customer_of_this_company_has_the_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(f"/customers/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CUSTOMER_NOT_FOUND"

  async def test_does_not_delete_when_the_dependents_cannot_be_counted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    # A count the database refuses (the TS's statement timeout, 57014, on sales_orders): the table is shadowed by a
    # view whose read raises it (on the row it reads).
    await add_dependents(session, company, user, customer, orders=1)
    await session.execute(text("ALTER TABLE sales_orders RENAME TO sales_orders_real"))
    await session.execute(
      text(
        "CREATE FUNCTION pg_temp.timeout() RETURNS boolean LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'canceling statement due to statement timeout' USING ERRCODE = '57014'; END $$"  # noqa: E501
      )
    )
    await session.execute(text("CREATE VIEW sales_orders AS SELECT * FROM sales_orders_real WHERE pg_temp.timeout()"))
    res = await client.delete(f"/customers/{customer}")
    assert res.status_code >= 500
    assert await customer_count(session, company) == 1


class TestListArchived:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/customers")).status_code == 401

  async def test_filters_on_archived_at_is_null_and_still_returns_the_active_roster(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_customer(session, company, user.id, name="Beta AB")
    await insert_customer(session, company, user.id, name="Alfa AB")
    archived = await insert_customer(session, company, user.id, name="Arkiverad AB")
    await session.execute(text("UPDATE customers SET archived_at = now() WHERE id = :id"), {"id": archived})
    res = await client.get("/customers")
    assert res.status_code == 200
    assert [c["name"] for c in res.json()["data"]] == ["Alfa AB", "Beta AB"]


class TestViewerGate:
  async def test_returns_403_with_swedish_message_when_require_write_permission_rejects(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await as_viewer(session, company, user)
    res = await client.post("/customers", json={"name": "Test customer", "customer_type": "company"})
    assert res.status_code == 403
    assert "läsbehörighet" in res.json()["error"]["message"]

  async def test_calls_require_write_permission_with_the_authenticated_user_id(
    self, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[tuple[Any, Any]] = []

    async def blocked(session: Any, user_id: Any, *, company_id: Any = None, role: Any = None) -> Any:
      calls.append((user_id, company_id))
      return auth_service.WritePermissionResult(ok=False, response=JSONResponse({"error": "blocked"}, status_code=403))

    monkeypatch.setattr(auth_service, "require_write_permission", blocked)
    await client.post("/customers", json={"name": "Test customer", "customer_type": "company"})
    # The wrapper hands over the company it already resolved so the guard does not resolve it again.
    assert calls == [(user.id, company)]


class TestCustomerInvoices:
  async def test_the_card_reads_the_columns_the_invoice_status_line_needs(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    base = {"user_id": user.id, "company_id": company, "customer_id": customer, "invoice_date": date(2026, 3, 1), "due_date": date(2026, 3, 31)}
    await insert_row(session, "invoices", {**base, "status": "sent", "invoice_number": "1001", "total": 1000, "remaining_amount": 400})
    (invoice,) = (await client.get(f"/customers/{customer}")).json()["data"]["invoices"]
    assert (invoice["invoice_number"], invoice["remaining_amount"], invoice["document_type"]) == ("1001", 400, "invoice")
    assert set(invoice) == {
      "id",
      "invoice_number",
      "external_invoice_number",
      "invoice_date",
      "due_date",
      "status",
      "total",
      "currency",
      "ore_rounding",
      "remaining_amount",
      "paid_at",
      "document_type",
      "credited_invoice_id",
      "credit_undone_at",
      "is_self_billed",
      "quote_status",
      "valid_until",
    }
