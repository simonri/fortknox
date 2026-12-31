"""Port of tests/pg/trial-suppression-byra.pg.test.ts: 20260826130300_suppress_trial_for_byra_companies (WL-10).

The company-creation trial trigger (the kept seed_trial_capability_grants) skips companies attached to a byrå team, already
entitled through the team-scoped partner grant, while personal-team and teamless companies keep the 30-day trial. It is AFTER
INSERT ON companies and reads NEW.team_id, so plain inserts exercise it on every creation path. Fortknox is free (RULINGS 17),
but the trigger and its grants stay under FORTKNOX_EVERYTHING_FREE, which the test suite turns off."""

from typing import Literal
from uuid import UUID

import pytest
from api.companies.capabilities import CapabilityGrantRow, company_capability_grant_rows
from api.companies.entitlement_keys import TRIAL_CAPABILITIES
from api.tests.fixtures.pg import insert_company, insert_user, scalar
from api.tests.integrity import knowledge_rows
from api.tests.integrity.test_pg_capability_collections_seed import grant_keys
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TRIAL_KEYS = sorted(TRIAL_CAPABILITIES)


async def insert_team(session: AsyncSession, created_by: UUID, kind: Literal["personal", "byra"]) -> UUID:
  team_id = await knowledge_rows.insert_team(session, created_by, "Trial Test Team", kind=kind)
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": created_by})
  return team_id


class TestTrialSuppressionForByraTeamCompanies:
  async def test_the_trial_seed_covers_the_full_eleven_key_trial_set(self) -> None:
    assert TRIAL_KEYS == [
      "ai",
      "bank_sync",
      "collections",
      "email_send",
      "multi_user",
      "shopify_sync",
      "signing",
      "skatteverket",
      "stripe_payments",
      "woocommerce_sync",
      "zettle_sync",
    ]

  async def test_a_company_created_under_a_byra_team_gets_no_trial_grants(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    company_id = await insert_company(session, owner, team_id=await insert_team(session, owner, "byra"))
    assert await grant_keys(session, company_id, "trial") == []

  async def test_a_company_created_under_a_personal_team_still_gets_the_full_trial(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, team_id=await insert_team(session, user_id, "personal"))
    assert await grant_keys(session, company_id, "trial") == TRIAL_KEYS

  async def test_a_teamless_company_still_gets_the_full_trial(self, session: AsyncSession) -> None:
    company_id = await insert_company(session, await insert_user(session), team_id=None)
    assert await grant_keys(session, company_id, "trial") == TRIAL_KEYS

  async def test_personal_team_trial_expiry_stays_created_at_plus_30_days(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, team_id=await insert_team(session, user_id, "personal"))
    expires_after_30_days = await scalar(
      session,
      """
        SELECT bool_and(g.expires_at = c.created_at + interval '30 days')
          FROM capability_grants g JOIN companies c ON c.id = g.company_id
         WHERE g.company_id = :c AND g.source = 'trial'
      """,
      c=company_id,
    )
    assert expires_after_30_days is True

  async def test_byra_suppression_does_not_block_non_trial_grants_on_the_same_company(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    team_id = await insert_team(session, owner, "byra")
    company_id = await insert_company(session, owner, team_id=team_id)
    await session.execute(text("INSERT INTO capability_grants (team_id, capability_key, source, expires_at) VALUES (:t, 'ai', 'manual', NULL)"), {"t": team_id})
    # The team-scoped partner grant cascades to the company through the capability gate's read.
    rows = await company_capability_grant_rows(session, company_id, ["ai"])
    assert rows == [CapabilityGrantRow("ai", None, "manual", team_id)]
