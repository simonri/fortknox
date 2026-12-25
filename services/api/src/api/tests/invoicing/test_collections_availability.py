"""Ports of src/lib/collections/__tests__/availability.test.ts, and the cases of
src/app/api/collections/availability/__tests__/route.test.ts the library decides (over the real library; the 401 is in
test_collections_routes.py)."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common import fetch as fetch_module
from api.companies import capabilities
from api.invoices.collections_availability import build_collections_availability, get_collections_availability
from api.invoices.collections_catalogue import reset_catalogue_cache_for_tests
from api.invoices.collections_flags import NO_COLLECTION_OBLIGATIONS, CollectionsConnectionFacts, CollectionsGateFacts, read_collections_env
from api.mcp import service as connect
from api.mcp.connect_catalogue_contract import safe_parse_catalogue_response
from api.models.user import User
from api.settings import settings
from api.tests.invoicing.collections_fakes import CATALOGUE_RESPONSE, COLLECTIONS_FEATURES, PROVIDER_PROFILE, fake_connector
from api.tests.invoicing.collections_world import insert_connection
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

COMPANY = "company-1"
DARK = read_collections_env({})
ON = read_collections_env({"COLLECTIONS_ENABLED": "1", "COLLECTIONS_PILOT_COMPANIES": COMPANY})
ENTRY = {"provider": PROVIDER_PROFILE, "features": COLLECTIONS_FEATURES}
BASE = "https://connect.example.test"
ACTIVE: CollectionsConnectionFacts = {
  "route": "connect",
  "state": "active",
  "subStatus": None,
  "health": "ok",
  "distributionEnabled": False,
  "ladderMode": None,
  "displayName": "Persisted Name",
}


def facts(**overrides: Any) -> CollectionsGateFacts:
  base: Any = {"companyId": COMPANY, "capability": True, "connection": None, "obligations": NO_COLLECTION_OBLIGATIONS}
  return {**base, **overrides}  # type: ignore[typeddict-item]


def build(**overrides: Any) -> dict[str, Any]:
  return build_collections_availability(**{"env": ON, "facts": facts(connection=ACTIVE), "sandbox": False, "provider": ENTRY, **overrides})


def subset(value: dict[str, Any], *keys: str) -> dict[str, Any]:
  return {key: value[key] for key in keys}


class TestBuildCollectionsAvailability:
  def test_reports_everything_off_on_a_dark_installation(self) -> None:
    a = build(env=DARK, facts=facts(capability=False), provider=None)
    assert a == {
      "enabled": False,
      "pilot": False,
      "capability": False,
      "obligations": False,
      "sandbox": False,
      "start": "hidden",
      "ladderEnabled": False,
      "deliveryEnabled": False,
      "connection": None,
      "provider": None,
      "displayName": None,
      "markUrl": None,
    }

  def test_names_the_provider_from_the_catalogue_first(self) -> None:
    a = build()
    assert a["displayName"] == "Acme Inkasso"
    assert a["provider"] == {**subset(PROVIDER_PROFILE, "displayName", "termsUrl", "feeSummarySv", "portalUrl"), "features": COLLECTIONS_FEATURES}
    assert a["start"] == "ready"

  def test_falls_back_to_the_name_persisted_on_the_connection_when_the_catalogue_is_down(self) -> None:
    a = build(provider=None)
    assert (a["provider"], a["displayName"]) == (None, "Persisted Name")
    assert a["connection"] == {k: v for k, v in ACTIVE.items() if k != "route"}

  def test_keeps_showing_an_open_case_with_every_start_gate_closed(self) -> None:
    a = build(env=DARK, facts=facts(capability=False, connection=ACTIVE, obligations={**NO_COLLECTION_OBLIGATIONS, "openCases": 1}), provider=None)
    assert subset(a, "start", "obligations", "displayName") == {"start": "hidden", "obligations": True, "displayName": "Persisted Name"}


class TestTheProviderMark:
  def test_points_at_the_mark_connect_serves_for_the_catalogue_provider(self) -> None:
    assert build(connect_base_url=BASE)["markUrl"] == f"{BASE}/providers/acme-inkasso.svg"

  def test_falls_back_to_the_provider_stored_on_the_connection_when_the_catalogue_is_down(self) -> None:
    a = build(facts=facts(connection={**ACTIVE, "providerRef": "stored-ref"}), provider=None, connect_base_url=BASE)
    assert a["markUrl"] == f"{BASE}/providers/stored-ref.svg"

  def test_has_none_without_a_connector_on_the_fake_route_or_in_a_sandbox(self) -> None:
    assert build()["markUrl"] is None
    assert build(facts=facts(connection={**ACTIVE, "route": "fake"}), connect_base_url=BASE)["markUrl"] is None
    assert build(sandbox=True, connect_base_url=BASE)["markUrl"] is None


class Connect:
  """globalThis.fetch towards Connect: the catalogue, or a network failure."""

  def __init__(self) -> None:
    self.urls: list[str] = []
    self.answer: Any = None

  async def __call__(self, url: str, _init: Any = None) -> httpx.Response:
    self.urls.append(url)
    if self.answer is None:
      raise TypeError("fetch failed")
    return httpx.Response(200, content=json.dumps(self.answer))


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Connect:
  """A connector key is configured and Connect is down until a case answers its catalogue."""
  reset_catalogue_cache_for_tests()
  fake_connector(monkeypatch)
  monkeypatch.setattr(connect, "get_connector_config", lambda: {"key": "gnubok_ck_x", "baseUrl": "https://connect.accounted.se"})
  fetch = Connect()
  monkeypatch.setattr(fetch_module, "fetch", fetch)
  return fetch


@pytest.mark.asyncio
class TestGetCollectionsAvailability:
  @staticmethod
  async def read(session: AsyncSession, *, env: Any, sandbox: bool, connection: CollectionsConnectionFacts | None = None) -> dict[str, Any]:
    async def load_facts(_session: AsyncSession, _company_id: Any) -> CollectionsGateFacts:
      return facts(connection=connection)

    async def is_sandbox(_session: AsyncSession, _company_id: Any) -> bool:
      return sandbox

    return await get_collections_availability(session, COMPANY, env=env, load_facts=load_facts, is_sandbox=is_sandbox)

  async def test_makes_no_connect_call_on_a_dark_installation(self, session: AsyncSession, service: Connect) -> None:
    assert (await self.read(session, env=DARK, sandbox=False))["start"] == "hidden"
    assert service.urls == []

  async def test_shows_the_fake_provider_to_a_sandbox_company(self, session: AsyncSession, service: Connect) -> None:
    a = await self.read(session, env=ON, sandbox=True)
    assert subset(a, "sandbox", "start", "displayName") == {"sandbox": True, "start": "activate", "displayName": "Acme Inkasso"}
    assert service.urls == []

  async def test_reads_the_catalogue_for_a_connection_without_open_work_while_every_start_gate_is_closed(self, session: AsyncSession, service: Connect) -> None:
    service.answer = CATALOGUE_RESPONSE
    a = await self.read(session, env=DARK, sandbox=False, connection=ACTIVE)
    assert (a["start"], a["displayName"]) == ("hidden", "Acme Inkasso")
    assert len(service.urls) == 1


def test_the_catalogue_contract_reads_the_contracts_own_fixture() -> None:
  parsed = safe_parse_catalogue_response(CATALOGUE_RESPONSE)
  assert parsed.success
  assert parsed.data == CATALOGUE_RESPONSE


@pytest.mark.asyncio
class TestTheRoute:
  """GET /collections/availability over the real library."""

  @pytest.fixture(autouse=True)
  def _dark(self, service: Connect, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ENABLED", "PILOT_COMPANIES", "LADDER_ENABLED", "DELIVERY_ENABLED", "FAKE_ADAPTER"):
      monkeypatch.setattr(settings, f"COLLECTIONS_{name}", "")
    self.capability: list[tuple[Any, str]] = []
    self.has_capability = False

    async def has_capability(_session: AsyncSession, company_id: Any, capability: str) -> bool:
      self.capability.append((company_id, capability))
      return self.has_capability

    monkeypatch.setattr(capabilities, "has_capability", has_capability)

  async def call(self, client: httpx.AsyncClient) -> dict[str, Any]:
    res = await client.get("/collections/availability")
    assert (res.status_code, res.headers["cache-control"]) == (200, "no-store")
    data: dict[str, Any] = res.json()["data"]
    return data

  async def test_answers_dark_with_nothing_configured_without_calling_connect(self, client: httpx.AsyncClient, company: UUID, service: Connect) -> None:
    data = await self.call(client)
    assert subset(data, "enabled", "pilot", "capability", "start", "provider", "displayName") == {
      "enabled": False,
      "pilot": False,
      "capability": False,
      "start": "hidden",
      "provider": None,
      "displayName": None,
    }
    assert service.urls == []

  async def test_asks_the_paid_capability_for_collections(self, client: httpx.AsyncClient, company: UUID) -> None:
    await self.call(client)
    assert self.capability == [(company, "collections")]

  async def test_shows_the_upgrade_note_to_a_pilot_company_without_the_capability_with_the_provider_from_the_catalogue(
    self, client: httpx.AsyncClient, company: UUID, service: Connect, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COLLECTIONS_ENABLED", "1")
    monkeypatch.setattr(settings, "COLLECTIONS_PILOT_COMPANIES", f"{company}, someone-else")
    service.answer = CATALOGUE_RESPONSE
    data = await self.call(client)
    assert subset(data, "enabled", "pilot", "capability", "start", "displayName") == {
      "enabled": True,
      "pilot": True,
      "capability": False,
      "start": "upgrade",
      "displayName": "Acme Inkasso",
    }
    assert data["provider"]["features"] == COLLECTIONS_FEATURES
    assert data["markUrl"] == "https://connect.accounted.se/providers/acme-inkasso.svg"
    assert service.urls == ["https://connect.accounted.se/api/connect/catalogue"]
    # Read once: the next page within the five minutes asks nothing.
    await self.call(client)
    assert len(service.urls) == 1

  async def test_asks_a_paying_pilot_company_to_activate_and_survives_the_catalogue_being_down(
    self, client: httpx.AsyncClient, company: UUID, service: Connect, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COLLECTIONS_ENABLED", "true")
    monkeypatch.setattr(settings, "COLLECTIONS_PILOT_COMPANIES", "*")
    self.has_capability = True
    data = await self.call(client)
    assert subset(data, "capability", "start", "provider", "displayName") == {"capability": True, "start": "activate", "provider": None, "displayName": None}
    assert len(service.urls) == 1

  async def test_keeps_showing_the_connection_and_its_open_work_with_every_start_gate_closed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    connection = await insert_connection(
      session, company, user.id, route="connect", display_name="Persisted Name", health="ok", ladder_mode="off", activated_at=datetime(2026, 10, 1, tzinfo=UTC)
    )
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="1")
    await session.execute(
      text("""
        INSERT INTO collection_cases (company_id, invoice_id, connection_id, origin, start_step, submission_status, provider_case_ref, stage,
                                      claim_amount, bank_check)
        VALUES (:c, :i, CAST(:n AS uuid), 'handover', 'reminder', 'registered', 'ref', 'reminder', 1250, '{}')
      """),
      {"c": company, "i": invoice, "n": connection},
    )
    data = await self.call(client)
    assert subset(data, "start", "obligations", "displayName") == {"start": "hidden", "obligations": True, "displayName": "Persisted Name"}
    assert data["connection"]["state"] == "active"
