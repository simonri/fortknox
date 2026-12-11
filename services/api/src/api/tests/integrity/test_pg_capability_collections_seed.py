"""Port of tests/pg/capability-collections-seed.pg.test.ts: the collections capability.

It was PAID-PLAN ONLY from 20261012030000 (product decision 2026-10-04): that backfill mirrored only the paid and
operator sources of each email_send grant (stripe, manual, comp). Since 20261022120000 (product decision 2026-10-22)
it is part of the trial: the company-creation trial seeds it, and that migration's backfill gives every running trial
a collections grant ending with the trial.

- The keys case reads api.companies.entitlement_keys, the port of src/lib/entitlements/keys.ts. It is behind the pin
  until the tenancy delta chunk holding keys.ts adds collections, signing, PAID_PLAN_ONLY_CAPABILITIES and
  TRIAL_CAPABILITIES; it reads them with getattr so the file collects meanwhile.
- The new-company case holds the kept seed_trial_capability_grants trigger to keys.ts's TRIAL_CAPABILITIES at the pin
  (copied below, as test_pg_capability_grants does).
- The two backfills are run as the TS ran its migration files, inside the test's rolled-back transaction: their data
  INSERT ... SELECT verbatim. 20261022120000's CREATE OR REPLACE of seed_trial_capability_grants is not replayed; the
  schema already carries a later body (20261028130000).
- hasCapability is the TS's own gate query: company_capability_grant_rows (its python_service port,
  api.companies.capabilities) with the expiry check, and no company_capability_config row switching the key off.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies import entitlement_keys
from api.companies.capabilities import company_capability_grant_rows
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# src/lib/entitlements/keys.ts TRIAL_CAPABILITIES at the pin (PAID_CAPABILITIES; PAID_PLAN_ONLY_CAPABILITIES is empty).
TRIAL_CAPABILITIES = (
  "ai",
  "bank_sync",
  "skatteverket",
  "email_send",
  "stripe_payments",
  "woocommerce_sync",
  "shopify_sync",
  "zettle_sync",
  "multi_user",
  "collections",
  "signing",
)

# supabase/migrations/20261012030000_collections_capability_backfill.sql, verbatim.
EMAIL_SEND_BACKFILL = """
insert into public.capability_grants
  (company_id, team_id, capability_key, source, granted_at, expires_at, metadata)
select
  g.company_id,
  g.team_id,
  'collections',
  g.source,
  g.granted_at,
  g.expires_at,
  jsonb_build_object(
    'backfilled_from', 'email_send',
    'backfill_migration', '20261012030000'
  )
from public.capability_grants g
where g.capability_key = 'email_send'
  and g.source in ('stripe', 'manual', 'comp')
on conflict (company_id, team_id, capability_key, source) do nothing
"""

# supabase/migrations/20261022120000_collections_in_trial.sql, its backfill verbatim.
TRIAL_BACKFILL = """
INSERT INTO public.capability_grants
  (company_id, team_id, capability_key, source, granted_at, expires_at, metadata)
SELECT
  g.company_id,
  NULL,
  'collections',
  'trial',
  now(),
  g.expires_at,
  jsonb_build_object(
    'backfilled_from', 'bank_sync',
    'backfill_migration', '20261022120000'
  )
FROM public.capability_grants g
JOIN public.companies c ON c.id = g.company_id
WHERE g.capability_key = 'bank_sync'
  AND g.source = 'trial'
  AND g.team_id IS NULL
  AND (g.expires_at IS NULL OR g.expires_at > now())
  AND NOT EXISTS (
    SELECT 1 FROM public.capability_grants x
    WHERE x.capability_key = 'collections'
      AND (x.expires_at IS NULL OR x.expires_at > now())
      AND (x.company_id = g.company_id OR (c.team_id IS NOT NULL AND x.team_id = c.team_id))
  )
ON CONFLICT (company_id, team_id, capability_key, source) DO NOTHING
"""

FAR_END = datetime(2099, 1, 4, tzinfo=UTC)


async def grant_keys(session: AsyncSession, company_id: UUID, source: str | None = None) -> list[str]:
  rows = await session.execute(
    text("""
      SELECT capability_key FROM capability_grants
       WHERE company_id = :c AND (CAST(:s AS text) IS NULL OR source = :s)
       ORDER BY capability_key
    """),
    {"c": company_id, "s": source},
  )
  return [r.capability_key for r in rows]


async def has_capability(session: AsyncSession, company_id: UUID, key: str) -> bool:
  """The capability gate's rule (lib/entitlements/has-capability.ts): an unexpired company or team grant from
  company_capability_grant_rows, and no company_capability_config row switching the key off."""
  now = datetime.now(UTC)
  granted = any(g.expires_at is None or g.expires_at > now for g in await company_capability_grant_rows(session, company_id, [key]))
  disabled = (
    await session.execute(
      text("SELECT EXISTS (SELECT 1 FROM company_capability_config WHERE company_id = :c AND capability_key = :k AND enabled = false)"),
      {"c": company_id, "k": key},
    )
  ).scalar_one()
  return granted and not disabled


async def insert_team(session: AsyncSession, owner: UUID) -> UUID:
  team_id = uuid4()
  await session.execute(text("INSERT INTO teams (id, name, created_by, kind) VALUES (:id, 'Byrå', :u, 'byra')"), {"id": team_id, "u": owner})
  return team_id


async def bare_company(session: AsyncSession, user_id: UUID, name: str, team_id: UUID | None = None) -> UUID:
  """A company with nothing but the grants the test gives it (the trial trigger's rows removed)."""
  company_id = await insert_company(session, user_id, name=name, team_id=team_id)
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})
  return company_id


async def give(
  session: AsyncSession, *, key: str, source: str, expires_at: datetime | None, company_id: UUID | None = None, team_id: UUID | None = None
) -> None:
  await session.execute(
    text("INSERT INTO capability_grants (company_id, team_id, capability_key, source, expires_at) VALUES (:c, :t, :k, :s, :e)"),
    {"c": company_id, "t": team_id, "k": key, "s": source, "e": expires_at},
  )


async def collections_rows(session: AsyncSession, *, company_id: UUID | None = None, team_id: UUID | None = None) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT source, expires_at, company_id, team_id, metadata FROM capability_grants
       WHERE capability_key = 'collections'
         AND ((CAST(:c AS uuid) IS NOT NULL AND company_id = :c) OR (CAST(:t AS uuid) IS NOT NULL AND team_id = :t))
       ORDER BY source
    """),
    {"c": company_id, "t": team_id},
  )
  return [dict(r) for r in rows.mappings()]


class TestCollectionsCapabilityPartOfTheTrial:
  @behind_pin("files", "src/lib/entitlements/keys.ts", "keys.ts gains collections and TRIAL_CAPABILITIES (20261022120000)")
  async def test_is_paid_and_in_the_trial(self) -> None:
    assert "collections" in entitlement_keys.PAID_CAPABILITIES
    assert "collections" not in getattr(entitlement_keys, "PAID_PLAN_ONLY_CAPABILITIES", ())
    assert "collections" in getattr(entitlement_keys, "TRIAL_CAPABILITIES", ())

  async def test_a_new_company_gets_the_trial_keys_collections_among_them(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)

    assert await grant_keys(session, company_id, "trial") == sorted(TRIAL_CAPABILITIES)
    assert "collections" in await grant_keys(session, company_id, "trial")
    assert await has_capability(session, company_id, "collections") is True
    assert await has_capability(session, company_id, "email_send") is True

  async def test_a_company_created_under_a_byra_team_gets_no_collections_grant_either(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    team_id = await insert_team(session, owner)
    company_id = await insert_company(session, owner, name="Klient AB", team_id=team_id)
    assert await grant_keys(session, company_id) == []


class TestEmailSendBackfill20261012030000:
  async def test_copies_stripe_manual_team_scoped_too_and_comp_rows_with_their_expiry_skips_trial_and_connector_rows(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)

    stripe_co = await bare_company(session, user_id, "Backfill AB")
    await give(session, company_id=stripe_co, key="email_send", source="stripe", expires_at=FAR_END)

    comp_co = await bare_company(session, user_id, "Backfill AB")
    await give(session, company_id=comp_co, key="email_send", source="comp", expires_at=None)

    trial_co = await bare_company(session, user_id, "Backfill AB")
    await give(session, company_id=trial_co, key="email_send", source="trial", expires_at=FAR_END)

    connector_co = await bare_company(session, user_id, "Backfill AB")
    await give(session, company_id=connector_co, key="email_send", source="connector", expires_at=FAR_END)

    team_id = await insert_team(session, user_id)
    await give(session, team_id=team_id, key="email_send", source="manual", expires_at=None)
    team_client = await bare_company(session, user_id, "Backfill AB", team_id)

    await session.execute(text(EMAIL_SEND_BACKFILL))

    stripe_rows = await collections_rows(session, company_id=stripe_co)
    assert len(stripe_rows) == 1
    assert stripe_rows[0]["source"] == "stripe"
    assert stripe_rows[0]["expires_at"] == FAR_END
    assert stripe_rows[0]["metadata"] == {"backfilled_from": "email_send", "backfill_migration": "20261012030000"}
    assert await has_capability(session, stripe_co, "collections") is True

    comp_rows = await collections_rows(session, company_id=comp_co)
    assert [(r["source"], r["expires_at"]) for r in comp_rows] == [("comp", None)]

    team_rows = await collections_rows(session, team_id=team_id)
    assert [(r["source"], r["company_id"], r["team_id"]) for r in team_rows] == [("manual", None, team_id)]
    # The team grant cascades to the byrå's client company.
    assert await has_capability(session, team_client, "collections") is True

    assert await collections_rows(session, company_id=trial_co) == []
    assert await has_capability(session, trial_co, "collections") is False
    assert await collections_rows(session, company_id=connector_co) == []

    # Re-running is a no-op (ON CONFLICT DO NOTHING on the grant key).
    await session.execute(text(EMAIL_SEND_BACKFILL))
    assert len(await collections_rows(session, company_id=stripe_co)) == 1


class TestTrialBackfill20261022120000:
  async def test_mirrors_each_unexpired_trial_with_its_expiry_and_gives_nothing_to_a_paid_a_lapsed_or_a_byra_company(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)

    trial_co = await bare_company(session, user_id, "Trial AB")
    await give(session, company_id=trial_co, key="bank_sync", source="trial", expires_at=FAR_END)

    paid_co = await bare_company(session, user_id, "Trial AB")
    await give(session, company_id=paid_co, key="bank_sync", source="trial", expires_at=FAR_END)
    await give(session, company_id=paid_co, key="collections", source="stripe", expires_at=FAR_END)

    lapsed_co = await bare_company(session, user_id, "Trial AB")
    await give(session, company_id=lapsed_co, key="bank_sync", source="trial", expires_at=datetime(2001, 1, 1, tzinfo=UTC))

    # A byrå client: the trial trigger seeds nothing for it, so it holds no trial grant to mirror.
    byra_team = await insert_team(session, user_id)
    byra_co = await insert_company(session, user_id, name="Klient AB", team_id=byra_team)

    await session.execute(text(TRIAL_BACKFILL))

    trial_rows = await collections_rows(session, company_id=trial_co)
    assert len(trial_rows) == 1
    assert trial_rows[0]["source"] == "trial"
    assert trial_rows[0]["expires_at"] == FAR_END
    assert trial_rows[0]["metadata"] == {"backfilled_from": "bank_sync", "backfill_migration": "20261022120000"}
    assert await has_capability(session, trial_co, "collections") is True

    assert [r["source"] for r in await collections_rows(session, company_id=paid_co)] == ["stripe"]
    assert await collections_rows(session, company_id=lapsed_co) == []
    assert await has_capability(session, lapsed_co, "collections") is False
    assert await collections_rows(session, company_id=byra_co) == []

    # Re-running is a no-op.
    await session.execute(text(TRIAL_BACKFILL))
    assert len(await collections_rows(session, company_id=trial_co)) == 1
