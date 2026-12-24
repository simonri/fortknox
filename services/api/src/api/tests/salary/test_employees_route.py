"""Port of src/app/api/salary/employees/__tests__/route.test.ts (17 cases): GET /salary/employees (masking, the mixed
plaintext/encrypted roster) and POST /salary/employees (insert payload, validation, error bodies).

The TS inspected the payload handed to a mocked `insert`; here the inserted row is read back from the database. The
production-key case sets the settings' environment to production with no key.
"""

import json
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.salary.personnummer import encrypt_personnummer
from api.settings import Environment, settings
from api.tests.salary.conftest import anonymous, count, insert_employee, refuse, row
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PLAINTEXT_PNR = "190001010000"
ENCRYPTED_SOURCE = "190203040000"
NEW_PNR = "199001019802"

CREATE_BASE = {
  "first_name": "Test",
  "last_name": "Testsson",
  "personnummer": NEW_PNR,
  "employment_start": "2026-01-01",
  "monthly_salary": 30000,
  "tax_table_number": 34,
  "tax_municipality": "Stockholm",
}


class TestGetEmployees:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/salary/employees")).status_code == 401

  async def test_does_not_500_on_a_mixed_plaintext_and_encrypted_roster(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_employee(session, company, user.id, personnummer=PLAINTEXT_PNR, raw_personnummer=PLAINTEXT_PNR, last_name="A")
    encrypted = encrypt_personnummer(ENCRYPTED_SOURCE)
    await insert_employee(session, company, user.id, personnummer=ENCRYPTED_SOURCE, raw_personnummer=encrypted, last_name="B")

    res = await client.get("/salary/employees")
    assert res.status_code == 200
    body = res.json()
    assert body["data"][0]["personnummer_masked"] == "19000101-XXXX"
    assert body["data"][1]["personnummer_masked"] == "19020304-XXXX"
    assert PLAINTEXT_PNR not in res.text
    assert encrypted not in res.text

  async def test_never_returns_the_mask_under_the_writable_key(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_employee(session, company, user.id, personnummer=ENCRYPTED_SOURCE)
    body = (await client.get("/salary/employees")).json()
    assert "personnummer" not in body["data"][0]
    assert body["data"][0]["personnummer_masked"] == "19020304-XXXX"

  async def test_strips_personnummer_last4(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_employee(session, company, user.id, personnummer=ENCRYPTED_SOURCE)
    body = (await client.get("/salary/employees")).json()
    assert "personnummer_last4" not in body["data"][0]
    assert "personnummer" not in body["data"][0]
    assert body["data"][0]["personnummer_masked"] == "19020304-XXXX"


async def _inserted(session: AsyncSession, company: UUID) -> dict:
  return await row(session, "employees", (await session.execute(_ID_SQL, {"c": company})).scalar_one())


from sqlalchemy import text

_ID_SQL = text("SELECT id FROM employees WHERE company_id = :c")


async def _none_inserted(session: AsyncSession, company: UUID) -> bool:
  return await count(session, "SELECT count(*) FROM employees WHERE company_id = :c", c=company) == 0


class TestPostEmployees:
  async def test_create_response_carries_the_mask_only(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/salary/employees", json=CREATE_BASE)
    assert res.status_code == 201
    body = res.json()
    assert body["data"]["personnummer_masked"] == "19900101-XXXX"
    assert "personnummer" not in body["data"]
    assert "personnummer_last4" not in body["data"]
    assert NEW_PNR not in json.dumps(body)
    assert "9802" not in json.dumps(body)

  async def test_inserts_the_jamkning_percentage_and_validity(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/salary/employees",
      json={**CREATE_BASE, "jamkning_percentage": 12.5, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": "2026-12-31"},
    )
    assert res.status_code == 201
    stored = await _inserted(session, company)
    assert float(stored["jamkning_percentage"]) == 12.5
    assert stored["jamkning_valid_from"].isoformat() == "2026-01-01"
    assert stored["jamkning_valid_to"].isoformat() == "2026-12-31"

  async def test_400_on_a_jamkning_percentage_without_an_end_date(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/salary/employees", json={**CREATE_BASE, "jamkning_percentage": 12.5, "jamkning_valid_from": "2026-01-01"})
    assert res.status_code == 400
    assert await _none_inserted(session, company)

  async def test_inserts_the_kollektivavtal_semesterlon_rate(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/salary/employees", json={**CREATE_BASE, "vacation_pay_rate": 0.135})
    assert res.status_code == 201
    assert float((await _inserted(session, company))["vacation_pay_rate"]) == 0.135

  async def test_leaves_vacation_pay_rate_to_its_null_column_default_when_omitted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    res = await client.post("/salary/employees", json=CREATE_BASE)
    assert res.status_code == 201
    assert (await _inserted(session, company))["vacation_pay_rate"] is None

  async def test_400_on_a_rate_below_the_statutory_floor(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/salary/employees", json={**CREATE_BASE, "vacation_pay_rate": 0.1})
    assert res.status_code == 400
    assert await _none_inserted(session, company)

  async def test_400_on_a_percentage_entered_raw(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/salary/employees", json={**CREATE_BASE, "vacation_pay_rate": 13.5})
    assert res.status_code == 400
    assert await _none_inserted(session, company)

  async def test_leaves_the_jamkning_fields_to_their_null_column_default_when_omitted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    res = await client.post("/salary/employees", json=CREATE_BASE)
    assert res.status_code == 201
    stored = await _inserted(session, company)
    assert (stored["jamkning_percentage"], stored["jamkning_valid_from"], stored["jamkning_valid_to"]) == (None, None, None)

  async def test_returns_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/salary/employees", json=CREATE_BASE)).status_code == 401

  @pytest.mark.parametrize(("extra", "stored"), [({}, "tjansteman"), ({"personnel_category": "arbetare"}, "arbetare")])
  async def test_inserts_the_personnel_category_tjansteman_when_omitted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, extra: dict[str, str], stored: str
  ) -> None:
    res = await client.post("/salary/employees", json={**CREATE_BASE, **extra})
    assert res.status_code == 201
    assert (await _inserted(session, company))["personnel_category"] == stored

  async def test_400_on_an_unknown_personnel_category(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/salary/employees", json={**CREATE_BASE, "personnel_category": "kollektiv"})
    assert res.status_code == 400
    assert await _none_inserted(session, company)

  async def test_400_on_a_personnummer_failing_the_checksum(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/salary/employees", json={**CREATE_BASE, "personnummer": "199001019803"})
    assert res.status_code == 400
    assert await _none_inserted(session, company)

  async def test_409_duplicate_personnummer_carries_x_request_id(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await refuse(session, "employees", when="BEFORE INSERT", message="duplicate key value", errcode="23505")
    res = await client.post("/salary/employees", json=CREATE_BASE)
    assert res.status_code == 409
    assert res.json()["error"] == "En anställd med detta personnummer finns redan"
    assert res.headers["X-Request-Id"].startswith("req_")

  async def test_500_generic_insert_error_carries_x_request_id(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await refuse(session, "employees", when="BEFORE INSERT", message="canceling statement due to statement timeout", errcode="57014")
    res = await client.post("/salary/employees", json=CREATE_BASE)
    assert res.status_code == 500
    assert isinstance(res.json()["error"], str)
    assert res.headers["X-Request-Id"].startswith("req_")

  async def test_503_when_the_key_is_missing_in_production(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "")
    monkeypatch.delenv("FORTKNOX_PERSONNUMMER_ENCRYPTION_KEY", raising=False)

    res = await client.post("/salary/employees", json=CREATE_BASE)

    assert res.status_code == 503
    body = res.json()
    assert body["error"]["code"] == "PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"
    assert "PERSONNUMMER_ENCRYPTION_KEY" in body["error"]["message"]
    assert "Kontakta supporten" in body["error"]["message"]
    assert "PERSONNUMMER_ENCRYPTION_KEY" in body["error"]["message_en"]
    assert body["error"]["requestId"].startswith("req_")
    assert res.headers["X-Request-Id"] == body["error"]["requestId"]
    assert await _none_inserted(session, company)
    assert NEW_PNR not in json.dumps(body)
