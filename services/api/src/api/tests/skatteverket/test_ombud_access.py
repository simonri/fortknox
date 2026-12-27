"""Port of src/lib/skatteverket/__tests__/ombud-access.test.ts, the core side of the ombud seam (api.integrations.skatteverket): with
the integration absent, unwired or failing the answer is "no ombud", core's BankID-only behaviour."""

from typing import Any

import pytest
from api.integrations.registry import extension_registry
from api.integrations.skatteverket import get_skatteverket_ombud_appointment, has_skatteverket_ombud_read_access, is_skatteverket_ombud_enabled
from api.integrations.types import Extension
from api.skatteverket.extension import skatteverket_extension
from api.tests.skatteverket.world import World
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOT_APPOINTED = {"state": "none", "predatesOptIn": False}


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Any:
  def register(**services: Any) -> None:
    extension = Extension(id="skatteverket", name="Skatteverket", version="1.0.0", services=services)
    monkeypatch.setattr(extension_registry, "get", {"skatteverket": extension}.get)

  return register


async def test_no_when_the_integration_is_not_registered(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(extension_registry, "get", lambda _id: None)
  assert await is_skatteverket_ombud_enabled() is False
  assert await has_skatteverket_ombud_read_access(session, "company-1") is False


async def test_no_when_it_does_not_wire_the_services(session: AsyncSession, wire: Any) -> None:
  wire()
  assert await is_skatteverket_ombud_enabled() is False
  assert await has_skatteverket_ombud_read_access(session, "company-1") is False


async def test_passes_the_answers_through_per_company(session: AsyncSession, wire: Any) -> None:
  async def enabled() -> bool:
    return True

  async def read_access(_session: AsyncSession, company_id: str) -> bool:
    return company_id == "company-1"

  wire(isOmbudEnabled=enabled, hasOmbudReadAccess=read_access)
  assert await is_skatteverket_ombud_enabled() is True
  assert await has_skatteverket_ombud_read_access(session, "company-1") is True
  assert await has_skatteverket_ombud_read_access(session, "company-2") is False


async def test_a_failing_lookup_is_a_no_and_leaves_the_transaction_usable(session: AsyncSession, wire: Any) -> None:
  async def boom() -> bool:
    raise RuntimeError("boom")

  async def refused_read(session: AsyncSession, _company_id: str) -> bool:
    await session.execute(text("SELECT 1/0"))
    return True

  wire(isOmbudEnabled=boom, hasOmbudReadAccess=refused_read)
  assert await is_skatteverket_ombud_enabled() is False
  assert await has_skatteverket_ombud_read_access(session, "company-1") is False
  assert (await session.execute(text("SELECT 1"))).scalar_one() == 1


async def test_passes_the_appointment_through_and_reads_a_missing_or_failing_lookup_as_not_appointed(session: AsyncSession, wire: Any) -> None:
  waiting = {"state": "waiting", "predatesOptIn": False}

  async def appointment(_session: AsyncSession, company_id: str) -> dict[str, Any]:
    if company_id != "company-1":
      raise RuntimeError("db down")
    return waiting

  wire(getOmbudAppointment=appointment)
  assert await get_skatteverket_ombud_appointment(session, "company-1") == waiting
  assert await get_skatteverket_ombud_appointment(session, "company-2") == NOT_APPOINTED
  wire()
  assert await get_skatteverket_ombud_appointment(session, "company-1") == NOT_APPOINTED


async def test_the_integration_wires_all_three(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  """Its real services, over a company that never opted in."""
  monkeypatch.setattr(extension_registry, "get", {"skatteverket": skatteverket_extension}.get)
  services = skatteverket_extension.services or {}
  assert {"isOmbudEnabled", "hasOmbudReadAccess", "getOmbudAppointment"} <= services.keys()
  company_id = "00000000-0000-4000-8000-000000000001"
  assert await has_skatteverket_ombud_read_access(world.session, company_id) is False
  assert await get_skatteverket_ombud_appointment(world.session, company_id) == NOT_APPOINTED
