"""api.companies.team_agreement (src/lib/entitlements/team-agreement.ts has no TS test): the WL-10 byrå agreement."""

from datetime import UTC, datetime, timedelta

import pytest
from api.companies.team_agreement import TeamAgreement, get_team_agreement
from api.models.user import User
from api.tests.tenancy.conftest import make_company, new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def team_grant(session: AsyncSession, team_id: object, key: str, source: str = "manual", expires_at: datetime | None = None) -> None:
  await session.execute(
    text("INSERT INTO capability_grants (team_id, capability_key, source, expires_at) VALUES (:t, :k, :s, :e)"),
    {"t": team_id, "k": key, "s": source, "e": expires_at},
  )


async def test_none_without_a_team(session: AsyncSession, user: User) -> None:
  assert await get_team_agreement(session, await make_company(session, user)) is None


async def test_none_for_a_personal_team_even_with_a_manual_grant(session: AsyncSession, user: User) -> None:
  team_id = await new_team(session, user, kind="personal")
  company_id = await make_company(session, user, team_id=team_id)
  await team_grant(session, team_id, "ai")
  assert await get_team_agreement(session, company_id) is None


async def test_a_byra_team_with_an_open_ended_or_unexpired_manual_grant_covers_the_company(session: AsyncSession, user: User) -> None:
  team_id = await new_team(session, user, kind="byra", name="Siffra")
  company_id = await make_company(session, user, team_id=team_id)
  await session.execute(text("DELETE FROM capability_grants WHERE team_id = :t"), {"t": team_id})
  assert await get_team_agreement(session, company_id) is None
  await team_grant(session, team_id, "ai", expires_at=datetime.now(UTC) + timedelta(days=30))
  assert await get_team_agreement(session, company_id) == TeamAgreement("Siffra")


async def test_expired_non_manual_and_seat_grants_are_no_agreement(session: AsyncSession, user: User) -> None:
  team_id = await new_team(session, user, kind="byra")
  company_id = await make_company(session, user, team_id=team_id)
  await session.execute(text("DELETE FROM capability_grants WHERE team_id = :t"), {"t": team_id})
  await team_grant(session, team_id, "ai", expires_at=datetime.now(UTC) - timedelta(minutes=1))
  await team_grant(session, team_id, "bank_sync", source="comp")
  await team_grant(session, team_id, "multi_user")
  assert await get_team_agreement(session, company_id) is None


async def test_a_failed_read_is_none_and_leaves_the_transaction_usable(session: AsyncSession, user: User) -> None:
  # Accounted's companies read answered data: null on a non-UUID companyId (22P02), so the function returned null.
  assert await get_team_agreement(session, "not-a-uuid") is None
  assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
