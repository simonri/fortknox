"""src/app/api/vat/validate/__tests__/route.test.ts, through the real route against the migrated database. VIES is faked; the
customer is a row, and the drafts' sync is observed by its calls."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import service as invoices
from api.models.user import User
from api.tests.vat.conftest import Filer, MakeFiler, anonymous
from api.vat import service as vat
from fastapi import FastAPI
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

URL = "/vat/validate"
VALID = {"valid": True, "name": "Test GmbH", "address": "Berlin", "country_code": "DE", "vat_number": "DE123456789"}


class Vies:
  def __init__(self) -> None:
    self.answer: dict[str, Any] = VALID
    self.asked: list[str] = []


@pytest.fixture(autouse=True)
def vies(monkeypatch: pytest.MonkeyPatch) -> Vies:
  fake = Vies()

  async def validate_vat_number(raw_vat_number: str) -> dict[str, Any]:
    fake.asked.append(raw_vat_number)
    return fake.answer

  monkeypatch.setattr(vat, "validate_vat_number", validate_vat_number)
  return fake


@pytest.fixture(autouse=True)
def synced(monkeypatch: pytest.MonkeyPatch) -> list[tuple[UUID, str]]:
  """Open drafts re-derive their VAT header after a passing check."""
  calls: list[tuple[UUID, str]] = []

  async def sync_draft_vat_headers_for_customer(session: Any, company_id: Any, customer_id: Any) -> int:
    calls.append((company_id, str(customer_id)))
    return 0

  monkeypatch.setattr(invoices, "sync_draft_vat_headers_for_customer", sync_draft_vat_headers_for_customer)
  return calls


async def _customer(filer: Filer) -> str:
  statement = text("INSERT INTO customers (user_id, company_id, name, customer_type, country) VALUES (:u, :c, 'Test GmbH', 'eu_business', 'DE') RETURNING id")
  return str((await filer.session.execute(statement, {"u": filer.user_id, "c": filer.company_id})).scalar_one())


async def _vat_columns(filer: Filer, customer_id: str) -> tuple[Any, ...]:
  statement = text("SELECT vat_number, vat_number_validated, vat_number_validated_at IS NOT NULL FROM customers WHERE id = :id")
  return tuple((await filer.session.execute(statement, {"id": UUID(customer_id)})).one())


class TestValidateVatNumber:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    response = await anonymous(app, "POST", URL, json={"vat_number": "DE123456789"})
    assert response.status_code == 401

  async def test_returns_400_when_vat_number_is_missing(self, client: httpx.AsyncClient, filer: Filer) -> None:
    assert (await client.post(URL, json={})).status_code == 400

  async def test_returns_400_when_vat_number_is_too_short(self, client: httpx.AsyncClient, filer: Filer, vies: Vies) -> None:
    assert (await client.post(URL, json={"vat_number": "DE"})).status_code == 400
    assert vies.asked == []

  async def test_returns_a_valid_result_from_vies(self, client: httpx.AsyncClient, filer: Filer, vies: Vies) -> None:
    response = await client.post(URL, json={"vat_number": "DE123456789"})
    assert response.status_code == 200
    assert response.json() == VALID
    assert vies.asked == ["DE123456789"]

  async def test_returns_an_invalid_result_from_vies(self, client: httpx.AsyncClient, filer: Filer, vies: Vies) -> None:
    vies.answer = {"valid": False, "country_code": "DE", "vat_number": "DE000000000"}
    response = await client.post(URL, json={"vat_number": "DE000000000"})
    assert response.status_code == 200
    assert response.json() == vies.answer

  async def test_updates_the_customer_when_customer_id_provided_and_valid(self, client: httpx.AsyncClient, filer: Filer) -> None:
    customer_id = await _customer(filer)
    response = await client.post(URL, json={"vat_number": "DE 123456789", "customer_id": customer_id})
    assert response.status_code == 200
    assert await _vat_columns(filer, customer_id) == ("DE123456789", True, True)

  async def test_does_not_update_the_customer_when_validation_fails(self, client: httpx.AsyncClient, filer: Filer, vies: Vies) -> None:
    vies.answer = {"valid": False, "error": "Invalid VAT number format"}
    customer_id = await _customer(filer)
    response = await client.post(URL, json={"vat_number": "DE12345", "customer_id": customer_id})
    assert response.status_code == 200
    assert response.json()["valid"] is False
    assert await _vat_columns(filer, customer_id) == (None, False, False)

  async def test_handles_a_vies_service_error_gracefully(self, client: httpx.AsyncClient, filer: Filer, vies: Vies) -> None:
    vies.answer = {"valid": False, "error": "Could not verify VAT number. Service temporarily unavailable."}
    response = await client.post(URL, json={"vat_number": "DE123456789"})
    assert response.status_code == 200
    assert "unavailable" in response.json()["error"]

  async def test_rederives_the_customers_drafts_after_a_passing_check(self, client: httpx.AsyncClient, filer: Filer, synced: list[tuple[UUID, str]]) -> None:
    customer_id = await _customer(filer)
    assert (await client.post(URL, json={"vat_number": "DE123456789", "customer_id": customer_id})).status_code == 200
    assert synced == [(filer.company_id, customer_id)]

  async def test_leaves_drafts_alone_when_the_check_fails_or_no_customer_is_named(
    self, client: httpx.AsyncClient, filer: Filer, vies: Vies, synced: list[tuple[UUID, str]]
  ) -> None:
    vies.answer = {"valid": False, "unavailable": True}
    await client.post(URL, json={"vat_number": "FR10819489626", "customer_id": str(uuid4())})
    vies.answer = {"valid": True, "vat_number": "FR10819489626"}
    await client.post(URL, json={"vat_number": "FR10819489626"})
    assert synced == []

  async def test_never_touches_another_companys_customer(self, client: httpx.AsyncClient, user: User, make_filer: MakeFiler) -> None:
    other = await make_filer()
    customer_id = await _customer(other)
    await make_filer()
    assert (await client.post(URL, json={"vat_number": "DE123456789", "customer_id": customer_id})).status_code == 200
    assert await _vat_columns(other, customer_id) == (None, False, False)

  async def test_a_viewers_check_answers_but_writes_nothing(self, client: httpx.AsyncClient, filer: Filer, synced: list[tuple[UUID, str]]) -> None:
    """Accounted ran the update under RLS (customers_update needs current_user_can_write)."""
    customer_id = await _customer(filer)
    await filer.session.execute(text("SET LOCAL session_replication_role = replica"))
    await filer.session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c"), {"c": filer.company_id})
    await filer.session.execute(text("SET LOCAL session_replication_role = origin"))
    response = await client.post(URL, json={"vat_number": "DE123456789", "customer_id": customer_id})
    assert response.json() == VALID
    assert await _vat_columns(filer, customer_id) == (None, False, False)
    assert synced == []

  async def test_a_sandbox_company_never_reaches_vies(self, client: httpx.AsyncClient, make_filer: MakeFiler, vies: Vies) -> None:
    await make_filer(is_sandbox=True)
    response = await client.post(URL, json={"vat_number": "DE123456789"})
    assert response.status_code == 403
    assert response.json()["sandbox_blocked"] is True
    assert vies.asked == []
