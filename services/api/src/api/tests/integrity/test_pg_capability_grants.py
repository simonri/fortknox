"""Port of src/lib/entitlements/__tests__/capability-grants.pg.test.ts (migrations 20260628140000, 20260629120000,
20260818170000, 20260925081321).

- run: the capability_grants scope constraint, and the trial-grant trigger's rows (seed_trial_capability_grants,
  sql_integrity).
- `company_has_capability` is dropped (db_objects: no caller left; lib/entitlements/has-capability.ts reads
  company_capability_grant_rows), so the resolver cases call tenancy's api.companies.service.has_capability
  (tenancy.api.04) and company_capability_grant_rows is its python_service port. Expected values are kept, except
  the non-member case: the RPC raised 42501, and hasCapability turns that RPC error into false (fail-closed,
  has-capability.test.ts 'fails closed on any other RPC error'); the case asserts both halves.
- run (tenancy gate): the RLS read is the CompanyScoped hook (api.companies.scoping.company_scope).
- dropped (1 case): "forbids a member from self-granting (no INSERT policy)" asserted an RLS refusal for the
  `authenticated` role. Fortknox has no client database role and no RLS (PLAN 4.1 step 4); no route writes
  capability_grants for a member (DECISIONS 2026-11-15, platform.tests.01).

The trigger seeds every new company with trial grants, so the resolver cases clear them first, as Accounted's did.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from api.companies.capabilities import CapabilityGrantRowsRefused
from api.companies.scoping import company_scope
from api.companies.service import company_capability_grant_rows, has_capability
from api.models.platform import CapabilityGrant
from api.tests.fixtures.pg import as_user, insert_company, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# src/lib/entitlements/keys.ts TRIAL_CAPABILITIES (tenancy's to port with lib/entitlements); the trigger's hardcoded
# list must equal it (20261028130000 at the pin added collections and signing).
PAID_CAPABILITIES = (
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


def _future() -> datetime:
  return datetime.now(UTC) + timedelta(days=1)


def _past() -> datetime:
  return datetime.now(UTC) - timedelta(days=1)


async def _insert_grant(
  session: AsyncSession,
  *,
  key: str,
  company_id: UUID | None = None,
  team_id: UUID | None = None,
  source: str = "manual",
  expires_at: datetime | None = None,
) -> None:
  await session.execute(
    text("INSERT INTO capability_grants (company_id, team_id, capability_key, source, expires_at) VALUES (:c, :t, :k, :s, :e)"),
    {"c": company_id, "t": team_id, "k": key, "s": source, "e": expires_at},
  )


async def _clear_grants(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})


async def _insert_team(session: AsyncSession, created_by: UUID) -> UUID:
  team_id = uuid4()
  await session.execute(text("INSERT INTO teams (id, name, created_by) VALUES (:id, 'Firm', :u)"), {"id": team_id, "u": created_by})
  return team_id


class TestEntitlementAxis:
  async def test_is_false_when_no_grant_exists(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    assert await has_capability(session, s.company_id, "ai") is False

  async def test_is_true_for_an_unexpired_company_scoped_grant(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    await _insert_grant(session, company_id=s.company_id, key="ai", expires_at=_future())
    assert await has_capability(session, s.company_id, "ai") is True

  async def test_treats_a_null_expiry_as_never_expiring(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    await _insert_grant(session, company_id=s.company_id, key="ai", source="comp")
    assert await has_capability(session, s.company_id, "ai") is True

  async def test_is_false_once_the_grant_has_expired(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    await _insert_grant(session, company_id=s.company_id, key="ai", source="trial", expires_at=_past())
    assert await has_capability(session, s.company_id, "ai") is False

  async def test_cascades_a_firm_team_scoped_grant_to_the_client_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    team_id = await _insert_team(session, s.user_id)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": s.company_id})
    await _insert_grant(session, team_id=team_id, key="skatteverket", expires_at=_future())
    assert await has_capability(session, s.company_id, "skatteverket") is True


class TestEnablementAxis:
  async def test_is_false_when_entitled_but_explicitly_disabled(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    await _insert_grant(session, company_id=s.company_id, key="ai")
    await session.execute(text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, 'ai', false)"), {"c": s.company_id})
    assert await has_capability(session, s.company_id, "ai") is False


class TestTenantGuard:
  async def test_raises_42501_when_a_non_member_asks_about_a_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    outsider = await insert_user(session)
    async with as_user(session, outsider):
      with pytest.raises(CapabilityGrantRowsRefused, match="unauthorized") as raised:
        await company_capability_grant_rows(session, s.company_id, ["ai"], False)
      assert raised.value.sqlstate == "42501"
      # The resolver fails closed on the refusal instead of raising.
      assert await has_capability(session, s.company_id, "ai") is False

  async def test_lets_a_member_resolve_their_own_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      # Entitled through the auto-seeded trial grant.
      assert await has_capability(session, s.company_id, "ai") is True


class TestCapabilityGrantsScope:
  async def test_lets_a_member_read_their_own_grants_but_hides_them_from_non_members(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    await _insert_grant(session, company_id=s.company_id, key="ai")
    query = select(CapabilityGrant.id).where(CapabilityGrant.company_id == s.company_id)
    async with company_scope(session, s.user_id, s.company_id):
      assert len((await session.execute(query)).all()) == 1
    outsider = await insert_user(session)
    outsider_company = await insert_company(session, outsider)
    async with company_scope(session, outsider, outsider_company):
      assert len((await session.execute(query)).all()) == 0


class TestScopeConstraint:
  async def test_rejects_a_grant_with_neither_company_id_nor_team_id(self, session: AsyncSession) -> None:
    async with refused(session):
      await _insert_grant(session, key="ai")

  async def test_rejects_a_grant_with_both_company_id_and_team_id(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    team_id = await _insert_team(session, s.user_id)
    async with refused(session):
      await _insert_grant(session, company_id=s.company_id, team_id=team_id, key="ai")


class TestTrialGrantSeeding:
  async def test_grants_a_new_company_a_30_day_trial_on_the_paid_keys_at_creation(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    rows = (
      await session.execute(
        text("SELECT capability_key, source, expires_at FROM capability_grants WHERE company_id = :c ORDER BY capability_key"), {"c": company_id}
      )
    ).all()
    assert [r[0] for r in rows] == sorted(PAID_CAPABILITIES)
    assert all(r[1] == "trial" for r in rows)
    assert all(r[2] is not None for r in rows)

  async def test_the_seeded_trial_entitles_the_company(self, session: AsyncSession) -> None:
    # The last assertion of Accounted's seeding case (rpc(companyId, 'ai') is true), split out because it needs the
    # resolver.
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    assert await has_capability(session, company_id, "ai") is True

  async def test_does_not_seed_free_keys(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    assert await has_capability(session, company_id, "cloud_backup") is False
    assert await has_capability(session, company_id, "org_lookup") is False


class TestCompanyCapabilityGrantRows:
  async def _byra_client(self, session: AsyncSession) -> tuple[UUID, UUID, UUID]:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    firm_owner = await insert_user(session)
    team_id = await _insert_team(session, firm_owner)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": s.company_id})
    # The client company's user is a company member only, never a team member.
    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": s.user_id})
    await session.execute(text("DELETE FROM capability_grants WHERE team_id = :t"), {"t": team_id})
    return s.user_id, s.company_id, team_id

  async def test_returns_the_teams_grant_to_a_company_member_outside_the_team(self, session: AsyncSession) -> None:
    user_id, company_id, team_id = await self._byra_client(session)
    await _insert_grant(session, team_id=team_id, key="ai")
    async with as_user(session, user_id, company_id):
      rows = await company_capability_grant_rows(session, company_id, ["ai"], False)
    assert [(r.capability_key, r.team_id, r.source) for r in rows] == [("ai", team_id, "manual")]

  async def test_returns_company_and_team_rows_narrowed_to_the_requested_keys(self, session: AsyncSession) -> None:
    user_id, company_id, team_id = await self._byra_client(session)
    await _insert_grant(session, company_id=company_id, key="ai", source="trial", expires_at=_future())
    await _insert_grant(session, team_id=team_id, key="bank_sync")
    await _insert_grant(session, team_id=team_id, key="skatteverket", expires_at=_past())
    async with as_user(session, user_id, company_id):
      rows = await company_capability_grant_rows(session, company_id, ["ai", "skatteverket"], False)
    # Expired rows come back too: the caller derives trial and grace state from them.
    assert sorted(r.capability_key for r in rows) == ["ai", "skatteverket"]

  async def test_returns_only_connector_sourced_rows_when_connector_only_is_set(self, session: AsyncSession) -> None:
    _, company_id, _ = await self._byra_client(session)
    await _insert_grant(session, company_id=company_id, key="bank_sync", source="trial", expires_at=_future())
    await _insert_grant(session, company_id=company_id, key="bank_sync", source="connector", expires_at=_future())
    rows = await company_capability_grant_rows(session, company_id, ["bank_sync"], True)
    assert [r.source for r in rows] == ["connector"]

  async def test_raises_42501_when_a_non_member_asks_about_a_company(self, session: AsyncSession) -> None:
    _, company_id, _ = await self._byra_client(session)
    outsider = await insert_user(session)
    async with as_user(session, outsider):
      with pytest.raises(Exception, match="unauthorized"):
        await company_capability_grant_rows(session, company_id, ["ai"], False)
