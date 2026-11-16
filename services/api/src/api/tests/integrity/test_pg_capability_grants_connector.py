"""Port of src/lib/entitlements/__tests__/capability-grants-connector.pg.test.ts (4 cases, all ported; migrations
20260831170000 and 20260831180000): capability_grants.source accepts 'connector', a connector grant must expire, and
the trial-seed trigger never hands a hosted company a connector grant.

`company_has_capability` is dropped (db_objects); the resolver is tenancy's api.companies.service.has_capability,
called with no user as the pool's service connection did.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from api.companies.entitlement_keys import CONNECTOR_CAPABILITIES, PAID_CAPABILITIES
from api.companies.service import has_capability
from api.settings import Environment, settings
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "ENV", Environment.testing)
  for name in ("SELF_HOSTED", "FORCE_PAYWALL", "DISABLE_PAYWALL"):
    monkeypatch.setattr(settings, name, "")


def future(days: int = 1) -> datetime:
  return datetime.now(UTC) + timedelta(days=days)


async def clear_grants(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})


async def insert(session: AsyncSession, company_id: UUID, key: str, source: str, expires_at: datetime | None) -> None:
  await session.execute(
    text("INSERT INTO capability_grants (company_id, capability_key, source, expires_at) VALUES (:c, :k, :s, :e)"),
    {"c": company_id, "k": key, "s": source, "e": expires_at},
  )


async def test_accepts_connector_and_still_rejects_an_unknown_source(session: AsyncSession) -> None:
  s = await seed_company(session)
  await clear_grants(session, s.company_id)
  await insert(session, s.company_id, "bank_sync", "connector", future())
  assert await has_capability(session, s.company_id, "bank_sync") is True

  async with refused(session, match="capability_grants_source_check"):
    await insert(session, s.company_id, "bank_sync", "bogus", future())


async def test_upserts_on_the_scope_key_source_identity_like_the_stripe_writer(session: AsyncSession) -> None:
  s = await seed_company(session)
  await clear_grants(session, s.company_id)
  later = future(2)
  for expires_at in (future(), later):
    await session.execute(
      text("""
        INSERT INTO capability_grants (company_id, team_id, capability_key, source, expires_at)
        VALUES (:c, NULL, 'skatteverket', 'connector', :e)
        ON CONFLICT (company_id, team_id, capability_key, source) DO UPDATE SET expires_at = EXCLUDED.expires_at
      """),
      {"c": s.company_id, "e": expires_at},
    )
  row = (
    await session.execute(
      text("""
        SELECT count(*) AS n, max(expires_at) AS expires_at FROM capability_grants
        WHERE company_id = :c AND capability_key = 'skatteverket' AND source = 'connector'
      """),
      {"c": s.company_id},
    )
  ).one()
  assert row.n == 1
  assert row.expires_at == later


async def test_the_trial_seed_writes_no_connector_rows_and_nothing_for_connector_only_keys(session: AsyncSession) -> None:
  s = await seed_company(session)
  rows = (await session.execute(text("SELECT capability_key, source FROM capability_grants WHERE company_id = :c"), {"c": s.company_id})).all()
  assert not any(r.source == "connector" for r in rows)
  connector_only = [k for k in CONNECTOR_CAPABILITIES if k not in PAID_CAPABILITIES]
  assert len(connector_only) > 0
  for key in connector_only:
    assert not any(r.capability_key == key for r in rows), f"no trial grant for {key}"


async def test_rejects_a_connector_grant_without_an_expiry_other_sources_keep_null(session: AsyncSession) -> None:
  s = await seed_company(session)
  await clear_grants(session, s.company_id)
  async with refused(session, match="capability_grants_connector_expiry_check"):
    await insert(session, s.company_id, "bank_sync", "connector", None)
  await insert(session, s.company_id, "bank_sync", "manual", None)
  assert await has_capability(session, s.company_id, "bank_sync") is True
