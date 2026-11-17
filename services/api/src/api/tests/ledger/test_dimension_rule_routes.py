"""Port of src/app/api/dimensions/__tests__/rules.test.ts (13): /dimensions/rules and /dimensions/rules/{id}.

The rules run against the migrated database: the TS's queued lookups (dimension, value, chart, the RULE_SELECT row)
are the rows a test inserts, and the queued 23505 is the real UNIQUE (account_number, dimension_id).
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.ledger.conftest import anonymous, insert_account, insert_dimension, insert_dimension_value
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_rule(session: AsyncSession, company: UUID, account_number: str, dimension_id: UUID, rule_type: str, value_id: UUID | None) -> UUID:
  rule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO account_dimension_rules (id, company_id, account_number, dimension_id, rule_type, value_id)
      VALUES (:id, :c, :n, :d, :t, :v)
    """),
    {"id": rule_id, "c": company, "n": account_number, "d": dimension_id, "t": rule_type, "v": value_id},
  )
  return rule_id


class Seed:
  def __init__(self, dimension_id: UUID, value_id: UUID) -> None:
    self.dimension_id = dimension_id
    self.value_id = value_id

  def default_body(self) -> dict[str, Any]:
    return {"account_number": "4010", "dimension_id": str(self.dimension_id), "rule_type": "default", "value_id": str(self.value_id)}


@pytest_asyncio.fixture
async def seed(session: AsyncSession, company: UUID, user: User) -> Seed:
  dimension = await insert_dimension(session, company, 6, "Projekt", is_system=True, resets_annually=False)
  value = await insert_dimension_value(session, company, dimension, "P001", name="Projekt Alpha")
  await insert_account(session, company, user.id, "4010")
  await insert_account(session, company, user.id, "5010")
  return Seed(dimension, value)


class TestListRules:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/dimensions/rules")).status_code == 401

  async def test_maps_rows_through_the_dto(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seed: Seed) -> None:
    rule = await insert_rule(session, company, "4010", seed.dimension_id, "default", seed.value_id)
    await insert_rule(session, company, "5010", seed.dimension_id, "required", None)

    res = await client.get("/dimensions/rules")
    assert res.status_code == 200
    rules = res.json()["data"]["rules"]
    assert len(rules) == 2
    assert rules[0] == {
      "account_dimension_rule_id": str(rule),
      "account_number": "4010",
      "dimension_id": str(seed.dimension_id),
      "sie_dim_no": 6,
      "dimension_name": "Projekt",
      "rule_type": "default",
      "value_id": str(seed.value_id),
      "value_code": "P001",
      "value_name": "Projekt Alpha",
      "is_active": True,
    }
    # A required rule has no value: the DTO carries explicit nulls.
    assert {k: rules[1][k] for k in ("rule_type", "value_id", "value_code", "value_name")} == {
      "rule_type": "required",
      "value_id": None,
      "value_code": None,
      "value_name": None,
    }

  async def test_rejects_a_malformed_account_number_filter_with_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/dimensions/rules", params={"account_number": "40"})
    assert res.status_code == 400
    # validateQuery's canonical envelope.
    assert res.json()["type"] == "validation_error"


class TestCreateRule:
  async def test_creates_a_default_rule_with_201(self, client: httpx.AsyncClient, seed: Seed) -> None:
    res = await client.post("/dimensions/rules", json=seed.default_body())
    assert res.status_code == 201
    rule = res.json()["data"]["rule"]
    assert rule["account_dimension_rule_id"]
    assert rule["rule_type"] == "default"
    assert rule["value_code"] == "P001"

  async def test_rejects_a_required_rule_that_carries_a_value(self, client: httpx.AsyncClient, seed: Seed) -> None:
    res = await client.post("/dimensions/rules", json={**seed.default_body(), "rule_type": "required"})
    assert res.status_code == 400

  async def test_rejects_a_default_rule_without_a_value(self, client: httpx.AsyncClient, seed: Seed) -> None:
    body = seed.default_body()
    del body["value_id"]
    assert (await client.post("/dimensions/rules", json=body)).status_code == 400

  async def test_returns_404_for_a_dimension_the_company_does_not_have(self, client: httpx.AsyncClient, session: AsyncSession, user: User, seed: Seed) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_dimension(session, other, 6, "Projekt", is_system=True)
    res = await client.post("/dimensions/rules", json={**seed.default_body(), "dimension_id": str(foreign)})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_NOT_FOUND"

  async def test_maps_the_unique_violation_to_409_dimension_rule_exists(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seed: Seed
  ) -> None:
    await insert_rule(session, company, "4010", seed.dimension_id, "required", None)
    res = await client.post("/dimensions/rules", json=seed.default_body())
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "DIMENSION_RULE_EXISTS"


class TestUpdateRule:
  async def test_pauses_a_rule_via_is_active_without_touching_the_value(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seed: Seed
  ) -> None:
    rule = await insert_rule(session, company, "4010", seed.dimension_id, "default", seed.value_id)
    res = await client.patch(f"/dimensions/rules/{rule}", json={"is_active": False})
    assert res.status_code == 200
    data = res.json()["data"]["rule"]
    assert data["is_active"] is False
    assert data["account_dimension_rule_id"] == str(rule)
    assert data["value_id"] == str(seed.value_id)

  async def test_rejects_switching_to_required_while_the_stored_value_remains(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seed: Seed
  ) -> None:
    rule = await insert_rule(session, company, "4010", seed.dimension_id, "default", seed.value_id)
    res = await client.patch(f"/dimensions/rules/{rule}", json={"rule_type": "required"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"

  async def test_returns_404_for_a_rule_outside_the_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User, seed: Seed) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    dimension = await insert_dimension(session, other, 6, "Projekt", is_system=True)
    await insert_account(session, other, user.id, "4010")
    rule = await insert_rule(session, other, "4010", dimension, "required", None)
    res = await client.patch(f"/dimensions/rules/{rule}", json={"is_active": False})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_RULE_NOT_FOUND"


class TestDeleteRule:
  async def test_deletes_the_rule_and_confirms(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seed: Seed) -> None:
    rule = await insert_rule(session, company, "4010", seed.dimension_id, "required", None)
    res = await client.delete(f"/dimensions/rules/{rule}")
    assert res.status_code == 200
    assert res.json()["data"]["deleted"] is True
    assert (await session.execute(text("SELECT count(*) FROM account_dimension_rules WHERE id = :id"), {"id": rule})).scalar_one() == 0

  async def test_returns_404_when_nothing_was_deleted(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(f"/dimensions/rules/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_RULE_NOT_FOUND"
