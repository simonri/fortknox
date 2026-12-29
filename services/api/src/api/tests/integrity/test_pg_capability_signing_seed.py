"""Port of tests/pg/capability-signing-seed.pg.test.ts: BankID document signing joined the paid plan and the trial as the
capability 'signing' at 20261028130000. The company-creation trial seeds it, and the migration's backfill mirrors every active
email_send grant (trial, stripe, manual incl. byrå team agreements, comp) with its source, scope and expiry.

The backfill is run as the TS ran its migration file, inside the test's rolled-back transaction: its data INSERT ... SELECT
verbatim. The migration's CREATE OR REPLACE of seed_trial_capability_grants is the body the schema already carries, and its index
is not replayed."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.companies.entitlement_keys import PAID_CAPABILITIES, PAID_PLAN_ONLY_CAPABILITIES, TRIAL_CAPABILITIES
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.integrity.test_pg_capability_collections_seed import FAR_END, bare_company, give, grant_keys, has_capability, insert_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# supabase/migrations/20261028130000_signing_capability.sql, its backfill verbatim.
BACKFILL = """
INSERT INTO public.capability_grants
  (company_id, team_id, capability_key, source, granted_at, expires_at, metadata)
SELECT
  g.company_id,
  g.team_id,
  'signing',
  g.source,
  now(),
  g.expires_at,
  jsonb_build_object(
    'backfilled_from', 'email_send',
    'backfill_migration', '20261028130000'
  )
FROM public.capability_grants g
WHERE g.capability_key = 'email_send'
  AND g.source IN ('trial', 'stripe', 'manual', 'comp')
  AND (g.expires_at IS NULL OR g.expires_at > now())
ON CONFLICT (company_id, team_id, capability_key, source) DO NOTHING
"""


async def signing_rows(session: AsyncSession, *, company_id: UUID | None = None, team_id: UUID | None = None) -> list[tuple[Any, ...]]:
  rows = await session.execute(
    text("""
      SELECT source, expires_at, company_id, team_id, metadata FROM capability_grants
       WHERE capability_key = 'signing' AND (company_id = CAST(:c AS uuid) OR team_id = CAST(:t AS uuid))
       ORDER BY source
    """),
    {"c": company_id, "t": team_id},
  )
  return [tuple(row) for row in rows]


class TestSigningCapabilityPartOfThePaidPlanAndTheTrial:
  async def test_is_paid_and_in_the_trial(self) -> None:
    assert "signing" in PAID_CAPABILITIES
    assert "signing" not in PAID_PLAN_ONLY_CAPABILITIES
    assert "signing" in TRIAL_CAPABILITIES

  async def test_a_new_company_gets_the_trial_keys_signing_among_them(self, session: AsyncSession) -> None:
    company_id = await insert_company(session, await insert_user(session))
    assert await grant_keys(session, company_id, "trial") == sorted(TRIAL_CAPABILITIES)
    assert await has_capability(session, company_id, "signing") is True

  async def test_a_company_created_under_a_byra_team_gets_no_signing_trial_either(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    company_id = await insert_company(session, owner, name="Klient AB", team_id=await insert_team(session, owner))
    assert await grant_keys(session, company_id) == []


class TestBackfill20261028130000:
  async def test_copies_trial_stripe_comp_and_team_scoped_manual_rows_with_their_expiry_skips_expired_and_connector_rows(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    mirrored = {"backfilled_from": "email_send", "backfill_migration": "20261028130000"}

    async def granted(source: str, expires_at: datetime | None) -> UUID:
      company_id = await bare_company(session, user_id, "Backfill AB")
      await give(session, company_id=company_id, key="email_send", source=source, expires_at=expires_at)
      return company_id

    trial_co = await granted("trial", FAR_END)
    stripe_co = await granted("stripe", FAR_END)
    comp_co = await granted("comp", None)
    lapsed_co = await granted("trial", datetime(2001, 1, 1, tzinfo=UTC))
    connector_co = await granted("connector", FAR_END)
    team_id = await insert_team(session, user_id)
    await give(session, team_id=team_id, key="email_send", source="manual", expires_at=None)
    team_client = await bare_company(session, user_id, "Backfill AB", team_id)

    await session.execute(text(BACKFILL))

    assert await signing_rows(session, company_id=trial_co) == [("trial", FAR_END, trial_co, None, mirrored)]
    assert await has_capability(session, trial_co, "signing") is True
    assert await signing_rows(session, company_id=stripe_co) == [("stripe", FAR_END, stripe_co, None, mirrored)]
    assert await signing_rows(session, company_id=comp_co) == [("comp", None, comp_co, None, mirrored)]
    assert await signing_rows(session, team_id=team_id) == [("manual", None, None, team_id, mirrored)]
    # The team grant cascades to the byrå's client company.
    assert await has_capability(session, team_client, "signing") is True

    assert await signing_rows(session, company_id=lapsed_co) == []
    assert await has_capability(session, lapsed_co, "signing") is False
    assert await signing_rows(session, company_id=connector_co) == []

    # Re-running is a no-op (ON CONFLICT DO NOTHING on the grant key).
    await session.execute(text(BACKFILL))
    assert len(await signing_rows(session, company_id=stripe_co)) == 1
