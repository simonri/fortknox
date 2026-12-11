"""api.companies.tic_refresh beside test_tic_refresh_outcomes.py (the pin's tic-refresh.test.ts): the action's result
codes, and the RLS-equivalent admin predicate on its writes and member scoping of its reads. ensure_tic_snapshot is the agent
module's stub, faked while stubbed."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent import service as agent
from api.common.port_stub import PortStub
from api.companies.tic_refresh import REFRESH_TIMEOUT_MS, refresh_company_profile
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_fakes")]

ORG = "556012-5790"
CLEANED = "5560125790"


class Fetch:
  def __init__(self, result: Any) -> None:
    self.result = result
    self.calls: list[tuple[Any, Any, int, str | None]] = []

  async def __call__(
    self, session: AsyncSession, user_id: Any, company_id: Any, *, upgrade_v1: bool = False, timeout_ms: int = 5_000, purpose: str | None = None
  ) -> Any:
    self.calls.append((user_id, company_id, timeout_ms, purpose))
    return self.result


@pytest_asyncio.fixture
async def fetched(monkeypatch: pytest.MonkeyPatch) -> Fetch:
  """The fake TIC fetch, only while ensure_tic_snapshot is still the agent module's stub (fake_while_stubbed for a
  coroutine): once agent ports it, these cases need their own TIC fake there."""
  fake = Fetch(agent.TicSnapshotResult(snapshot={"name": "Acme AB", "statuses": []}, source="fetched"))
  try:
    await agent.ensure_tic_snapshot(None, None, None)  # type: ignore[arg-type]
  except PortStub:
    monkeypatch.setattr(agent, "ensure_tic_snapshot", fake)
  return fake


async def with_settings(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("INSERT INTO company_settings (company_id) VALUES (:c) ON CONFLICT (company_id) DO NOTHING"), {"c": company_id})


async def org_state(session: AsyncSession, company_id: UUID) -> Any:
  return (await session.execute(text("SELECT org_number, tic_snapshot_fetched_at FROM companies WHERE id = :c"), {"c": company_id})).one()


async def test_refuses_without_a_user(session: AsyncSession, user: User, fetched: Fetch) -> None:
  company_id = await make_company(session, user)
  assert (await refresh_company_profile(session, None, company_id, ORG)).to_wire() == {"error": "unauthorized"}
  assert fetched.calls == []


async def test_refuses_a_malformed_org_number_before_writing(session: AsyncSession, user: User, fetched: Fetch) -> None:
  company_id = await make_company(session, user)
  assert (await refresh_company_profile(session, user.id, company_id, "123")).to_wire() == {"error": "org_number_invalid"}
  assert (await org_state(session, company_id)).org_number is None
  assert fetched.calls == []


async def test_persists_the_normalized_number_forces_staleness_and_returns_the_fresh_snapshot(session: AsyncSession, user: User, fetched: Fetch) -> None:
  company_id = await make_company(session, user)
  await with_settings(session, company_id)
  await session.execute(text("UPDATE companies SET tic_snapshot_fetched_at = now() WHERE id = :c"), {"c": company_id})
  result = await refresh_company_profile(session, user.id, company_id, ORG)
  wire = result.to_wire()
  assert wire["ok"] is True
  assert wire["snapshot"] == {"name": "Acme AB", "statuses": []}
  assert wire["fetchedAt"].endswith("Z")
  state = await org_state(session, company_id)
  assert state.org_number == CLEANED
  assert state.tic_snapshot_fetched_at is None
  assert fetched.calls == [(user.id, company_id, REFRESH_TIMEOUT_MS, "refresh")]


async def test_answers_not_found_when_tic_has_no_company_under_the_number(session: AsyncSession, user: User, fetched: Fetch) -> None:
  company_id = await make_company(session, user)
  await with_settings(session, company_id)
  fetched.result = agent.TicSnapshotResult(snapshot={"name": "Old"}, source="fallback", reason="not_found")
  assert (await refresh_company_profile(session, user.id, company_id, ORG)).to_wire() == {"error": "not_found"}


async def test_a_member_changes_nothing_but_gets_the_fetched_snapshot(session: AsyncSession, user: User, fetched: Fetch) -> None:
  # The companies UPDATE policy (user_is_company_admin) matched no row for a plain member; the member's RLS-scoped
  # ensureTicSnapshot still read the company and returned the fetch. The company's own number needs no write.
  company_id = await make_company(session, user)
  await session.execute(text("UPDATE companies SET org_number = :o, tic_snapshot_fetched_at = now() WHERE id = :c"), {"o": CLEANED, "c": company_id})
  member = await insert_user(session)
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": company_id, "u": member})
  result = (await refresh_company_profile(session, member, company_id, ORG)).to_wire()
  assert result["ok"] is True
  assert result["snapshot"] == {"name": "Acme AB", "statuses": []}
  assert (await org_state(session, company_id)).tic_snapshot_fetched_at is not None
  assert fetched.calls == [(member, company_id, REFRESH_TIMEOUT_MS, "refresh")]


async def test_an_outsider_changes_nothing_and_gets_no_fetch(session: AsyncSession, user: User, fetched: Fetch) -> None:
  # The RLS-scoped reads found neither row, so the number reads as a fill-in, which the settings write refuses.
  company_id = await make_company(session, user)
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": CLEANED, "c": company_id})
  outsider = await insert_user(session)
  assert (await refresh_company_profile(session, outsider, company_id, "202100-5489")).to_wire() == {"error": "persist_failed"}
  assert (await org_state(session, company_id)).org_number == CLEANED
  assert fetched.calls == []
