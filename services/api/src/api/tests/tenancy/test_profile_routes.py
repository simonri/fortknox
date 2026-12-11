"""GET /company/profile and POST /company/profile/refresh (api.companies.profile_endpoints, tenancy.web.01): the
settings Företag panel's companies-row read and refreshCompanyProfileAction as routes. The action's own codes are
tested in test_tic_refresh.py; these cases cover the route's wiring to the active company."""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.agent import service as agent
from api.common.port_stub import PortStub
from api.models.user import User
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture
from api.tests.tenancy.test_settings_core_routes import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_fakes")]


class Fetch:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, Any]] = []

  async def __call__(
    self, session: AsyncSession, user_id: Any, company_id: Any, *, upgrade_v1: bool = False, timeout_ms: int = 5_000, purpose: str = "lookup"
  ) -> Any:
    self.calls.append((user_id, company_id))
    return agent.TicSnapshotResult(snapshot={"name": "Acme AB"}, source="fetched")


@pytest_asyncio.fixture
async def fetched(monkeypatch: pytest.MonkeyPatch) -> Fetch:
  """The fake TIC fetch while ensure_tic_snapshot is the agent module's stub."""
  fake = Fetch()
  try:
    await agent.ensure_tic_snapshot(None, None, None)  # type: ignore[arg-type]
  except PortStub:
    monkeypatch.setattr(agent, "ensure_tic_snapshot", fake)
  return fake


class TestCompanyProfile:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/company/profile")).status_code == 401

  async def test_reads_the_active_company_snapshot(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(
      text("UPDATE companies SET tic_snapshot = CAST(:s AS jsonb), tic_snapshot_fetched_at = '2026-05-01T10:00:00Z', org_number = '5560125790' WHERE id = :c"),
      {"s": '{"name": "Acme AB", "bankgiro": "123-4567"}', "c": company},
    )
    response = await client.get("/company/profile")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["tic_snapshot"] == {"name": "Acme AB", "bankgiro": "123-4567"}
    assert data["org_number"] == "5560125790"
    assert data["tic_snapshot_fetched_at"].startswith("2026-05-01T10:00:00")

  async def test_a_company_without_a_snapshot_reads_nulls(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.get("/company/profile")
    assert response.status_code == 200
    assert response.json() == {"data": {"tic_snapshot": None, "tic_snapshot_fetched_at": None, "org_number": None}}


class TestRefreshCompanyProfile:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/company/profile/refresh", json={"orgNumber": "556012-5790"})).status_code == 401

  async def test_refreshes_the_active_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, fetched: Fetch) -> None:
    # A fill of the org number also writes the settings copy (tic-refresh.ts at the pin), so the company has a row.
    await session.execute(text("INSERT INTO company_settings (company_id) VALUES (:c) ON CONFLICT (company_id) DO NOTHING"), {"c": company})
    response = await client.post("/company/profile/refresh", json={"orgNumber": "556012-5790"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["snapshot"] == {"name": "Acme AB"}
    assert body["fetchedAt"].endswith("Z")
    assert fetched.calls == [(user.id, company)]
    org = (await session.execute(text("SELECT org_number FROM companies WHERE id = :c"), {"c": company})).scalar_one()
    assert org == "5560125790"

  async def test_a_malformed_or_missing_number_answers_the_action_code(self, client: httpx.AsyncClient, company: UUID, fetched: Fetch) -> None:
    assert (await client.post("/company/profile/refresh", json={"orgNumber": "123"})).json() == {"error": "org_number_invalid"}
    assert (await client.post("/company/profile/refresh", json={})).json() == {"error": "org_number_invalid"}
    assert (await client.post("/company/profile/refresh", content=b"nope")).json() == {"error": "org_number_invalid"}
    assert fetched.calls == []
