"""Ports of the customer card tests added at f55bc8614:

- src/app/api/customers/__tests__/email-clear.test.ts (14: email on both verbs)
- src/app/api/customers/__tests__/invoice-send-way.test.ts (9: invoice_send_way on both verbs)
- src/app/api/customers/__tests__/invoice-status-columns.test.ts (3: the invoices carry the status line columns)
- src/app/api/customers/__tests__/more-than-1000-rows.test.ts (1: every invoice of a customer)
- src/app/api/customers/__tests__/non-uuid-id.test.ts (5: an id that is not a uuid)

plus what those routes and the later doors (v1, the approval) read of api.customers.commands and no upstream unit test
pins: the dry runs, the staged ciphertext, the refusals' details.
"""

from collections.abc import Iterator
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.customers.commands import create_customer, update_customer
from api.models.user import User
from api.tests.parties.conftest import anonymous, insert_customer, insert_row, refuse, row
from api.tests.parties.owner_fakes import Vies, decrypt_personnummer, encrypt_personnummer
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PERSONAL_NUMBER = "19900101-1234"
BUSINESS = {"name": "Test AB", "customer_type": "swedish_business"}


async def customers(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM customers WHERE company_id = :c"), {"c": company})
  return [dict(r) for r in rows.mappings()]


class TestEmailOnCreate:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/customers", json={**BUSINESS, "email": ""})).status_code == 401
    assert await customers(session, company) == []

  # An empty string, a whitespace-only string, an omitted field: three TS cases.
  @pytest.mark.parametrize("sent", [{"email": ""}, {"email": "   "}, {}])
  async def test_creates_the_customer_without_an_email(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, sent: dict[str, str]) -> None:
    assert (await client.post("/customers", json={**BUSINESS, **sent})).status_code == 200
    [created] = await customers(session, company)
    assert created["email"] is None

  async def test_stores_a_valid_email(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post("/customers", json={**BUSINESS, "email": "billing@example.test"})).status_code == 200
    [created] = await customers(session, company)
    assert created["email"] == "billing@example.test"

  async def test_rejects_a_malformed_email_with_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post("/customers", json={**BUSINESS, "email": "not-an-email"})).status_code == 400
    assert await customers(session, company) == []


class TestEmailOnUpdate:
  @pytest_asyncio.fixture
  async def customer(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    return await insert_customer(session, company, user.id, email="billing@example.test")

  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, customer: UUID) -> None:
    assert (await anonymous(app, "PATCH", f"/customers/{customer}", json={"email": ""})).status_code == 401
    assert (await row(session, "customers", customer))["email"] == "billing@example.test"

  async def test_returns_404_when_the_customer_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/customers/{uuid4()}", json={"email": ""})).status_code == 404

  # Empty string, whitespace only, null: three TS cases.
  @pytest.mark.parametrize("body", [{"name": "Test AB", "email": ""}, {"email": "   "}, {"email": None}])
  async def test_clears_the_email(self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID, body: dict[str, Any]) -> None:
    assert (await client.patch(f"/customers/{customer}", json=body)).status_code == 200
    assert (await row(session, "customers", customer))["email"] is None

  async def test_updates_the_email_to_a_new_address(self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID) -> None:
    assert (await client.patch(f"/customers/{customer}", json={"email": "invoices@example.test"})).status_code == 200
    assert (await row(session, "customers", customer))["email"] == "invoices@example.test"

  async def test_leaves_the_email_untouched_when_the_field_is_omitted(self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID) -> None:
    assert (await client.patch(f"/customers/{customer}", json={"name": "New Name AB"})).status_code == 200
    stored = await row(session, "customers", customer)
    assert (stored["name"], stored["email"]) == ("New Name AB", "billing@example.test")

  async def test_rejects_a_malformed_email_with_400(self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID) -> None:
    assert (await client.patch(f"/customers/{customer}", json={"email": "not-an-email"})).status_code == 400
    assert (await row(session, "customers", customer))["email"] == "billing@example.test"


class TestInvoiceSendWayOnCreate:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/customers", json={**BUSINESS, "invoice_send_way": "peppol"})).status_code == 401
    assert await customers(session, company) == []

  async def test_stores_each_way_of_the_send_order(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    for way in ("peppol", "kivra", "billo", "email"):
      res = await client.post("/customers", json={**BUSINESS, "invoice_send_way": way})
      assert res.status_code == 200
      assert (await row(session, "customers", res.json()["data"]["id"]))["invoice_send_way"] == way

  async def test_stores_null_following_the_company_order_when_omitted_or_null(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post("/customers", json=BUSINESS)).status_code == 200
    assert (await client.post("/customers", json={**BUSINESS, "invoice_send_way": None})).status_code == 200
    assert [c["invoice_send_way"] for c in await customers(session, company)] == [None, None]

  async def test_rejects_anything_that_is_not_a_way_with_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    for way in ("manual", "post", "Peppol", ""):
      assert (await client.post("/customers", json={**BUSINESS, "invoice_send_way": way})).status_code == 400
    assert await customers(session, company) == []


class TestInvoiceSendWayOnUpdate:
  @pytest_asyncio.fixture
  async def customer(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    return await insert_customer(session, company, user.id, invoice_send_way="email")

  async def test_returns_404_when_the_customer_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/customers/{uuid4()}", json={"invoice_send_way": "peppol"})).status_code == 404

  async def test_sets_a_way(self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID) -> None:
    assert (await client.patch(f"/customers/{customer}", json={"invoice_send_way": "peppol"})).status_code == 200
    assert (await row(session, "customers", customer))["invoice_send_way"] == "peppol"

  async def test_clears_the_way_with_null(self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID) -> None:
    assert (await client.patch(f"/customers/{customer}", json={"invoice_send_way": None})).status_code == 200
    assert (await row(session, "customers", customer))["invoice_send_way"] is None

  async def test_leaves_the_way_untouched_when_the_field_is_omitted(self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID) -> None:
    assert (await client.patch(f"/customers/{customer}", json={"name": "Nytt Namn AB"})).status_code == 200
    assert (await row(session, "customers", customer))["invoice_send_way"] == "email"

  async def test_rejects_anything_that_is_not_a_way_with_400(self, client: httpx.AsyncClient, session: AsyncSession, customer: UUID) -> None:
    assert (await client.patch(f"/customers/{customer}", json={"invoice_send_way": "fax"})).status_code == 400
    assert (await row(session, "customers", customer))["invoice_send_way"] == "email"


class TestCustomerInvoices:
  async def test_selects_what_invoice_row_status_reads(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    await insert_row(
      session,
      "invoices",
      {
        "user_id": user.id,
        "company_id": company,
        "customer_id": customer,
        "status": "sent",
        "invoice_number": "F1",
        "invoice_date": date(2026, 8, 1),
        "due_date": date(2026, 9, 1),
      },
    )
    res = await client.get(f"/customers/{customer}")
    assert res.status_code == 200
    [invoice] = res.json()["data"]["invoices"]
    assert {
      "status",
      "due_date",
      "remaining_amount",
      "paid_at",
      "document_type",
      "credited_invoice_id",
      "invoice_number",
      "external_invoice_number",
      "is_self_billed",
      "quote_status",
      "valid_until",
      "ore_rounding",
      "total",
      "currency",
    } <= invoice.keys()

  async def test_answers_404_for_a_customer_that_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(f"/customers/{uuid4()}")).status_code == 404

  async def test_answers_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"/customers/{uuid4()}")).status_code == 401

  async def test_returns_every_one_of_the_customers_invoices_newest_first_with_id_as_tiebreaker(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    await session.execute(
      text("""
        INSERT INTO invoices (user_id, company_id, customer_id, status, invoice_date, due_date)
        SELECT :u, :c, :k, 'draft', CASE WHEN i = 1001 THEN DATE '2026-10-02' ELSE DATE '2026-10-01' END, DATE '2026-11-01'
        FROM generate_series(1, 1001) i
      """),
      {"u": user.id, "c": company, "k": customer},
    )
    res = await client.get(f"/customers/{customer}")
    assert res.status_code == 200
    invoices = res.json()["data"]["invoices"]
    assert len(invoices) == 1001
    assert invoices[0]["invoice_date"] == "2026-10-02"
    rest = [i["id"] for i in invoices[1:]]
    assert rest == sorted(rest)


@pytest.fixture
def statements(session: AsyncSession) -> Iterator[list[str]]:
  """Every statement the test's connection runs."""
  seen: list[str] = []
  connection = session.get_bind()

  def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    seen.append(statement)

  event.listen(connection, "before_cursor_execute", record)
  yield seen
  event.remove(connection, "before_cursor_execute", record)


NON_UUIDS = ["new", "undefined", "cccccccc-cccc-4ccc-8ccc-cccccccccccc-x"]


class TestNonUuidId:
  async def test_still_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/customers/new")).status_code == 401

  @pytest.mark.parametrize("customer_id", NON_UUIDS)
  @pytest.mark.parametrize("method", ["GET", "PATCH", "DELETE"])
  async def test_answers_404_customer_not_found_without_querying(
    self, client: httpx.AsyncClient, company: UUID, statements: list[str], method: str, customer_id: str
  ) -> None:
    res = await client.request(method, f"/customers/{customer_id}", **({"json": {"name": "Kund AB"}} if method == "PATCH" else {}))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CUSTOMER_NOT_FOUND"
    assert statements
    assert not [s for s in statements if "customers" in s or "invoices" in s]

  async def test_the_reveal_route_answers_the_same(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/customers/new/personal-number")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "CUSTOMER_NOT_FOUND")

  async def test_a_uuid_id_still_reaches_the_query(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, statements: list[str]
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    statements.clear()
    assert (await client.get(f"/customers/{customer}")).status_code == 200
    assert [s for s in statements if "FROM customers" in s]


class TestCommands:
  @pytest.fixture
  def ctx(self, session: AsyncSession, company: UUID, user: User) -> OperationContext:
    return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))

  async def test_a_duplicate_org_number_is_refused_without_echoing_it(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await refuse(session, "customers", when="BEFORE INSERT", errcode="23505")
    res = await client.post("/customers", json={**BUSINESS, "org_number": PERSONAL_NUMBER})
    assert res.status_code == 409
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("CUSTOMER_DUPLICATE_ORG_NUMBER", {"field": "org_number"})
    assert PERSONAL_NUMBER not in res.text

  async def test_a_failed_write_carries_the_database_reason(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    await refuse(session, "customers", when="BEFORE UPDATE")
    error = (await client.patch(f"/customers/{customer}", json={"name": "Ny"})).json()["error"]
    assert error["code"] == "CUSTOMER_UPDATE_FAILED"
    assert error["details"]["reason"]

  @pytest.mark.parametrize("body", [{}, {"personal_number": "********-1234"}])
  async def test_a_change_without_fields_is_a_validation_error(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, body: dict[str, Any]
  ) -> None:
    customer = await insert_customer(session, company, user.id, customer_type="individual")
    res = await client.patch(f"/customers/{customer}", json=body)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert "Ange minst ett fält" not in res.text

  async def test_stores_the_card_texts_and_reads_blank_as_none(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    texts = {"invoice_reference": "Anna", "invoice_marking": "PO-1"}
    res = await client.post("/customers", json={**BUSINESS, **texts})
    customer = res.json()["data"]["id"]
    stored = await row(session, "customers", customer)
    assert {k: stored[k] for k in texts} == texts
    assert (await client.patch(f"/customers/{customer}", json={"invoice_reference": "", "invoice_marking": ""})).status_code == 200
    stored = await row(session, "customers", customer)
    assert (stored["invoice_reference"], stored["invoice_marking"]) == (None, None)

  async def test_the_created_eu_business_carries_its_vies_verdict(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, vies: Vies) -> None:
    body = {"name": "Muster GmbH", "customer_type": "eu_business", "country": "DE", "vat_number": "DE811234567"}
    vies.result = {"valid": True, "vat_number": "DE811234567"}
    data = (await client.post("/customers", json=body)).json()["data"]
    assert data["vat_number_validated"] is True
    assert data["vat_number_validated_at"]
    vies.result = RuntimeError("down")
    data = (await client.post("/customers", json={**body, "name": "Andra GmbH"})).json()["data"]
    assert (data["vat_number_validated"], data["vat_number_validated_at"]) == (False, None)

  async def test_the_create_dry_run_writes_nothing_and_masks_the_personnummer(self, ctx: OperationContext, session: AsyncSession, company: UUID) -> None:
    body = {"name": "Anna", "customer_type": "individual", "country": "SE", "personal_number": PERSONAL_NUMBER}
    outcome = await create_customer(ctx, body, dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert (outcome.preview["id"], outcome.preview["personal_number"], outcome.preview["language"]) == (None, "********-1234", "sv")
    assert await customers(session, company) == []

  async def test_a_staged_ciphertext_is_stored_as_is_and_refused_on_a_business(self, ctx: OperationContext, session: AsyncSession) -> None:
    ciphertext = encrypt_personnummer(PERSONAL_NUMBER)
    outcome = await create_customer(ctx, {"name": "Anna", "customer_type": "individual", "country": "SE"}, personal_number_ciphertext=ciphertext)
    assert outcome.data["personal_number"] == "********-1234"
    assert (await row(session, "customers", outcome.data["id"]))["personal_number"] == ciphertext
    refused = await create_customer(ctx, {**BUSINESS, "country": "SE"}, personal_number_ciphertext=ciphertext)
    assert (refused.code, refused.details) == ("CUSTOMER_PERSONAL_NUMBER_NOT_ALLOWED", {"field": "personal_number"})

  async def test_a_staged_update_sets_clears_and_conflicts_on_the_personnummer(
    self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = str(await insert_customer(session, company, user.id, customer_type="individual"))
    conflict = await update_customer(ctx, customer, {"org_number": "19850505-5555"}, personal_number_ciphertext=encrypt_personnummer(PERSONAL_NUMBER))
    assert conflict.code == "CUSTOMER_PERSONAL_NUMBER_CONFLICT"
    assert (await update_customer(ctx, customer, {}, personal_number_ciphertext=encrypt_personnummer(PERSONAL_NUMBER))).ok
    assert decrypt_personnummer((await row(session, "customers", customer))["personal_number"]) == PERSONAL_NUMBER
    assert (await update_customer(ctx, customer, {}, personal_number_ciphertext=None)).ok
    assert (await row(session, "customers", customer))["personal_number"] is None

  async def test_the_update_dry_run_answers_each_changed_field_and_writes_nothing(
    self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = str(await insert_customer(session, company, user.id, city="Malmö"))
    outcome = await update_customer(ctx, customer, {"name": "Nytt AB", "city": "Malmö"}, dry_run=True)
    assert outcome.preview["changes"] == {"name": {"from": "Acme AB", "to": "Nytt AB"}}
    assert (outcome.preview["name"], outcome.preview["id"]) == ("Nytt AB", customer)
    assert (await row(session, "customers", customer))["name"] == "Acme AB"
