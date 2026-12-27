"""Port of src/lib/skatteverket/__tests__/connection-state.test.ts (crm#1701): whether the company's saldo is a reading it still has."""

from typing import Any

import pytest
from api.skatteverket import resolve_auth
from api.skatteverket.service import read_skatteverket_connection
from api.tests.banking.ingest_world import failing_statement
from api.tests.skatteverket.world import World

pytestmark = pytest.mark.asyncio


@pytest.fixture
def grant(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """The verified ombud grant, and the companies it was asked about."""
  asked: dict[str, Any] = {"granted": False, "companies": []}

  async def has_ombud_read_access(_session: Any, company_id: str) -> bool:
    asked["companies"].append(company_id)
    return asked["granted"]

  monkeypatch.setattr(resolve_auth, "has_ombud_read_access", has_ombud_read_access)
  return asked


async def test_a_token_row_of_any_member_whatever_its_status_is_a_connection(world: World, grant: dict[str, Any]) -> None:
  company = await world.company("5560000001")
  await world.token(company, status="needs_reconsent")
  assert await read_skatteverket_connection(world.session, company) == "connected"
  assert grant["companies"] == []


async def test_no_token_row_but_the_verified_ombud_grant_is_a_connection(world: World, grant: dict[str, Any]) -> None:
  company, other = await world.company("5560000001"), await world.company("5560000019", name="Annan AB")
  await world.token(other)
  grant["granted"] = True
  assert await read_skatteverket_connection(world.session, company) == "connected"
  assert grant["companies"] == [company]


async def test_neither_is_no_connection(world: World, grant: dict[str, Any]) -> None:
  assert await read_skatteverket_connection(world.session, await world.company("5560000001")) == "not_connected"


async def test_a_failed_token_read_is_unknown_never_not_connected(world: World, grant: dict[str, Any]) -> None:
  company = await world.company("5560000001")
  async with failing_statement(world.session, "FROM skatteverket_tokens"):
    assert await read_skatteverket_connection(world.session, company) == "unknown"
  assert grant["companies"] == []
