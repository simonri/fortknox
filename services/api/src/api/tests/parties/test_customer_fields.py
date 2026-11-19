"""Ports of the customer field tests:

- src/app/api/customers/__tests__/country.test.ts (11: country on POST /customers and PATCH /customers/{id})
- src/app/api/customers/__tests__/customer-number.test.ts (12: customer_number and invoice contact metadata)

The TS captured the insert/update payload its Supabase mock received; here the row the route wrote is read back, and
"nothing written" is a table without the row (or the row unchanged).
"""

from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.parties.conftest import insert_customer, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def customer_count(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM customers WHERE company_id = :c"), {"c": company})).scalar_one()


class TestCountryOnCreate:
  async def test_stores_a_country_name_as_its_iso_code(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/customers", json={"name": "Muster Handels GmbH", "customer_type": "eu_business", "country": "Germany", "vat_number": "DE811234567"}
    )
    assert res.status_code == 200
    assert (await row(session, "customers", res.json()["data"]["id"]))["country"] == "DE"

  async def test_derives_the_eu_country_from_the_vat_prefix_when_none_is_given(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Muster Handels GmbH", "customer_type": "eu_business", "vat_number": "DE811234567"})
    assert res.status_code == 200
    assert (await row(session, "customers", res.json()["data"]["id"]))["country"] == "DE"

  async def test_defaults_a_swedish_business_to_se_never_to_the_name_sweden(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Acme AB", "customer_type": "swedish_business"})
    assert res.status_code == 200
    assert (await row(session, "customers", res.json()["data"]["id"]))["country"] == "SE"

  async def test_rejects_an_eu_business_with_land_sverige(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/customers", json={"name": "Muster Handels GmbH", "customer_type": "eu_business", "country": "Sverige", "vat_number": "DE811234567"}
    )
    assert res.status_code == 400
    assert "country" in str(res.json()["error"])
    assert await customer_count(session, company) == 0

  async def test_rejects_a_vat_prefix_that_names_another_country_than_the_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Muster", "customer_type": "eu_business", "country": "FR", "vat_number": "DE811234567"})
    assert res.status_code == 400
    assert await customer_count(session, company) == 0

  async def test_rejects_a_country_it_cannot_read_as_a_code(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Acme AB", "customer_type": "swedish_business", "country": "Atlantis"})
    assert res.status_code == 400
    assert await customer_count(session, company) == 0


class TestCountryOnUpdate:
  async def test_normalises_a_country_name_before_writing_it(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, country="SE")
    res = await client.patch(f"/customers/{customer}", json={"country": "Sweden"})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["country"] == "SE"

  async def test_refuses_a_type_change_that_contradicts_the_stored_country(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, country="SE")
    res = await client.patch(f"/customers/{customer}", json={"customer_type": "eu_business"})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "CUSTOMER_COUNTRY_MISMATCH"
    assert error["details"]["issue"] == "EU_BUSINESS_COUNTRY_IS_SE"
    assert (await row(session, "customers", customer))["customer_type"] == "swedish_business"

  async def test_refuses_a_country_change_that_contradicts_the_stored_vat_prefix(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="eu_business", country="DE", vat_number="DE811234567")
    res = await client.patch(f"/customers/{customer}", json={"country": "Frankrike"})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "CUSTOMER_COUNTRY_MISMATCH"
    assert error["details"]["issue"] == "VAT_PREFIX_COUNTRY_MISMATCH"
    assert (await row(session, "customers", customer))["country"] == "DE"

  async def test_lets_a_contradictory_legacy_row_change_unrelated_fields(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="eu_business", country="SE", vat_number="DE811234567")
    res = await client.patch(f"/customers/{customer}", json={"email": "new@example.test"})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["email"] == "new@example.test"

  async def test_accepts_a_country_and_type_changed_together_into_a_consistent_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, country="SE")
    res = await client.patch(f"/customers/{customer}", json={"customer_type": "eu_business", "country": "de", "vat_number": "DE811234567"})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["country"] == "DE"


class TestCustomerNumberOnCreate:
  async def test_rejects_a_customer_number_longer_than_32_characters(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Test AB", "customer_type": "swedish_business", "customer_number": "X" * 33})
    assert res.status_code == 400
    assert await customer_count(session, company) == 0

  async def test_stores_a_trimmed_customer_number_on_create(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Test AB", "customer_type": "swedish_business", "customer_number": "  1001  "})
    assert res.status_code == 200
    assert res.json()["data"]["customer_number"] == "1001"
    assert (await row(session, "customers", res.json()["data"]["id"]))["customer_number"] == "1001"

  async def test_normalizes_an_empty_customer_number_to_null_on_create(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Test AB", "customer_type": "swedish_business", "customer_number": ""})
    assert res.status_code == 200
    assert (await row(session, "customers", res.json()["data"]["id"]))["customer_number"] is None

  async def test_defaults_customer_number_to_null_when_omitted(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/customers", json={"name": "Test AB", "customer_type": "swedish_business"})
    assert res.status_code == 200
    assert (await row(session, "customers", res.json()["data"]["id"]))["customer_number"] is None

  async def test_stores_customer_invoice_contact_metadata_on_create(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/customers",
      json={
        "name": "Test AB",
        "customer_type": "swedish_business",
        "contact_person": "Anna Andersson",
        "invoice_email_cc_addresses": ["finance@example.test"],
        "invoice_email_bcc_addresses": ["archive@example.test"],
      },
    )
    assert res.status_code == 200
    stored = await row(session, "customers", res.json()["data"]["id"])
    assert stored["contact_person"] == "Anna Andersson"
    assert stored["invoice_email_cc_addresses"] == ["finance@example.test"]
    assert stored["invoice_email_bcc_addresses"] == ["archive@example.test"]

  async def test_rejects_more_than_19_customer_invoice_copy_recipients(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/customers",
      json={"name": "Test AB", "customer_type": "swedish_business", "invoice_email_cc_addresses": [f"copy-{i}@example.test" for i in range(20)]},
    )
    assert res.status_code == 400
    assert await customer_count(session, company) == 0


class TestCustomerNumberOnUpdate:
  async def test_rejects_a_customer_number_longer_than_32_characters(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, customer_number="1")
    res = await client.patch(f"/customers/{customer}", json={"customer_number": "X" * 33})
    assert res.status_code == 400
    assert (await row(session, "customers", customer))["customer_number"] == "1"

  async def test_updates_the_customer_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.patch(f"/customers/{customer}", json={"customer_number": "K-42"})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["customer_number"] == "K-42"

  async def test_clears_the_customer_number_when_null_is_sent(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, customer_number="K-1")
    res = await client.patch(f"/customers/{customer}", json={"customer_number": None})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["customer_number"] is None

  async def test_clears_the_customer_number_when_an_empty_string_is_sent(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_number="K-1")
    res = await client.patch(f"/customers/{customer}", json={"customer_number": ""})
    assert res.status_code == 200
    assert (await row(session, "customers", customer))["customer_number"] is None

  async def test_leaves_the_customer_number_untouched_when_the_field_is_omitted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_number="K-1")
    res = await client.patch(f"/customers/{customer}", json={"name": "New Name AB"})
    assert res.status_code == 200
    stored = await row(session, "customers", customer)
    assert (stored["name"], stored["customer_number"]) == ("New Name AB", "K-1")

  async def test_updates_customer_invoice_contact_metadata(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, contact_person="Bo", invoice_email_cc_addresses=["a@example.test"])
    res = await client.patch(
      f"/customers/{customer}", json={"contact_person": "", "invoice_email_cc_addresses": [], "invoice_email_bcc_addresses": ["archive@example.test"]}
    )
    assert res.status_code == 200
    stored = await row(session, "customers", customer)
    assert stored["contact_person"] == ""
    assert stored["invoice_email_cc_addresses"] == []
    assert stored["invoice_email_bcc_addresses"] == ["archive@example.test"]
