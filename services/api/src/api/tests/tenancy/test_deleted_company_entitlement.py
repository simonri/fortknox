"""The bulk entitlement read for a deleted company, against real Postgres (port of
src/lib/entitlements/__tests__/deleted-company-entitlement.tool.test.ts, new at f55bc8614).

get_company_ids_with_capability is the work list of the bank-sync, Open Payments and skattekonto crons. A deleted
company is only companies.archived_at, and the grants that cover it outlive the delete: the 30-day trial the insert
trigger seeds, a company grant, a byrå team grant that never expires (accounted#198). behind_pin on has-capability.ts
until the part of tenancy.delta.07 that brings the resolver to the pin."""

from uuid import UUID, uuid4

import pytest
from api.companies.capabilities import get_company_ids_with_capability
from api.companies.entitlement_keys import CAPABILITY
from api.settings import Environment, settings
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  behind_pin("files", "src/lib/entitlements/has-capability.ts", "the archived-company filter (tenancy.delta.07)"),
]


@pytest.fixture(autouse=True)
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "ENV", Environment.testing)
  for name in ("SELF_HOSTED", "FORCE_PAYWALL", "DISABLE_PAYWALL"):
    monkeypatch.setattr(settings, name, "")


async def company(session: AsyncSession) -> UUID:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return company_id


async def set_archived(session: AsyncSession, company_id: UUID, archived: bool) -> None:
  await session.execute(text("UPDATE companies SET archived_at = CASE WHEN :a THEN now() END WHERE id = :c"), {"a": archived, "c": company_id})


async def only_grant(session: AsyncSession, company_id: UUID, key: str) -> None:
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})
  await session.execute(
    text("INSERT INTO capability_grants (company_id, capability_key, source, expires_at) VALUES (:c, :k, 'manual', NULL)"), {"c": company_id, "k": key}
  )


async def byra_team(session: AsyncSession, key: str) -> UUID:
  owner = await insert_user(session)
  team_id = uuid4()
  await session.execute(text("INSERT INTO teams (id, name, created_by) VALUES (:t, 'Byrå', :u)"), {"t": team_id, "u": owner})
  await session.execute(text("DELETE FROM capability_grants WHERE team_id = :t"), {"t": team_id})
  await session.execute(
    text("INSERT INTO capability_grants (team_id, capability_key, source, expires_at) VALUES (:t, :k, 'manual', NULL)"), {"t": team_id, "k": key}
  )
  return team_id


async def client_of(session: AsyncSession, team_id: UUID) -> UUID:
  company_id = await company(session)
  # Only the team grant covers it.
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})
  await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": company_id})
  return company_id


async def test_leaves_out_a_deleted_company_covered_by_its_trial_its_own_grant_or_a_byra_team_grant(session: AsyncSession) -> None:
  team_id = await byra_team(session, CAPABILITY.bank_sync)
  live_trial = await company(session)
  live_own = await company(session)
  await only_grant(session, live_own, CAPABILITY.bank_sync)
  live_client = await client_of(session, team_id)
  deleted_trial = await company(session)
  deleted_own = await company(session)
  await only_grant(session, deleted_own, CAPABILITY.bank_sync)
  deleted_client = await client_of(session, team_id)
  for company_id in (deleted_trial, deleted_own, deleted_client):
    await set_archived(session, company_id, True)

  asked = [str(c) for c in (live_trial, live_own, live_client, deleted_trial, deleted_own, deleted_client)]
  entitled = await get_company_ids_with_capability(session, asked, CAPABILITY.bank_sync)
  assert sorted(entitled) == sorted(str(c) for c in (live_trial, live_own, live_client))


async def test_answers_the_skattekonto_key_the_same_way_and_a_restored_company_is_entitled_again(session: AsyncSession) -> None:
  live = await company(session)
  deleted = await company(session)
  await set_archived(session, deleted, True)
  assert await get_company_ids_with_capability(session, [str(live), str(deleted)], CAPABILITY.skatteverket) == {str(live)}
  await set_archived(session, deleted, False)
  assert await get_company_ids_with_capability(session, [str(live), str(deleted)], CAPABILITY.skatteverket) == {str(live), str(deleted)}
