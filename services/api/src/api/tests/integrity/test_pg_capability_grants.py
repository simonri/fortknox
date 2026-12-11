"""Port of src/lib/entitlements/__tests__/capability-grants.pg.test.ts at f55bc8614 (migrations 20260628140000,
20260629120000, 20260818170000, 20260925081321).

- The capability gate reads grant rows through company_capability_grant_rows and decides expiry and enablement in code
  (api.companies.capabilities, the port of has-capability.ts), so the entitlement cases assert through that function,
  its python_service port, as Accounted's did through the RPC.
- The RLS reads (capability_grants, company_capability_config) are the CompanyScoped hook
  (api.companies.scoping.company_scope); a member's RPC read runs under as_user.
- dropped (1 case): "forbids a member from self-granting (no INSERT policy)" asserted an RLS refusal for the
  `authenticated` role. Fortknox has no client database role and no RLS (PLAN 4.1 step 4); no route writes
  capability_grants for a member (DECISIONS 2026-11-15, platform.tests.01).

The trigger seeds every new company with trial grants, so the entitlement cases clear them first, as Accounted's did.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from api.companies.capabilities import CapabilityGrantRow
from api.companies.scoping import company_scope
from api.companies.service import company_capability_grant_rows
from api.models.platform import CapabilityGrant
from api.models.tenancy import CompanyCapabilityConfig
from api.tests.fixtures.pg import as_user, insert_company, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# src/lib/entitlements/keys.ts TRIAL_CAPABILITIES (tenancy's to port with lib/entitlements); the trigger's hardcoded
# list must equal it (20261028130000 at the pin added collections and signing).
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


async def _grant_rows(session: AsyncSession, company_id: UUID, keys: list[str]) -> list[CapabilityGrantRow]:
  """No signed-in user, so the tenant guard passes as it did for Accounted's direct pool reads (the service-role door)."""
  rows = await company_capability_grant_rows(session, company_id, keys, False)
  return sorted(rows, key=lambda r: (r.capability_key, r.source))


async def _insert_team(session: AsyncSession, created_by: UUID) -> UUID:
  team_id = uuid4()
  await session.execute(text("INSERT INTO teams (id, name, created_by) VALUES (:id, 'Firm', :u)"), {"id": team_id, "u": created_by})
  return team_id


class TestEntitlementAxis:
  async def test_returns_nothing_when_no_grant_exists(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    assert await _grant_rows(session, s.company_id, ["ai"]) == []

  async def test_returns_an_unexpired_company_scoped_grant_with_its_expiry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    await _insert_grant(session, company_id=s.company_id, key="ai", expires_at=_future())
    rows = await _grant_rows(session, s.company_id, ["ai"])
    assert [(r.capability_key, r.source, r.team_id) for r in rows] == [("ai", "manual", None)]
    assert rows[0].expires_at is not None and rows[0].expires_at > datetime.now(UTC)

  async def test_returns_a_null_expiry_as_is(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    await _insert_grant(session, company_id=s.company_id, key="ai", source="comp")
    rows = await _grant_rows(session, s.company_id, ["ai"])
    assert [(r.capability_key, r.source, r.expires_at) for r in rows] == [("ai", "comp", None)]

  async def test_returns_an_expired_grant_too_for_the_caller_to_judge(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    await _insert_grant(session, company_id=s.company_id, key="ai", source="trial", expires_at=_past())
    rows = await _grant_rows(session, s.company_id, ["ai"])
    assert len(rows) == 1
    assert rows[0].expires_at is not None and rows[0].expires_at < datetime.now(UTC)

  async def test_cascades_a_firm_team_scoped_grant_to_the_client_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _clear_grants(session, s.company_id)
    team_id = await _insert_team(session, s.user_id)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": s.company_id})
    await _insert_grant(session, team_id=team_id, key="skatteverket", expires_at=_future())
    rows = await _grant_rows(session, s.company_id, ["skatteverket"])
    assert [(r.capability_key, r.team_id) for r in rows] == [("skatteverket", team_id)]


class TestEnablementAxis:
  async def test_shows_a_member_the_companys_explicit_disable_which_the_gate_reads(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await session.execute(text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, 'ai', false)"), {"c": s.company_id})
    query = select(CompanyCapabilityConfig.enabled).where(CompanyCapabilityConfig.company_id == s.company_id, CompanyCapabilityConfig.capability_key == "ai")
    async with company_scope(session, s.user_id, s.company_id):
      assert [r[0] for r in (await session.execute(query)).all()] == [False]


class TestCompanyCapabilityGrantRowsForAMember:
  async def test_returns_the_auto_seeded_trial_row_to_a_member(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      rows = await company_capability_grant_rows(session, s.company_id, ["ai"], False)
    assert [(r.capability_key, r.source) for r in rows] == [("ai", "trial")]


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
    assert [r[0] for r in rows] == sorted(TRIAL_CAPABILITIES)
    assert all(r[1] == "trial" for r in rows)
    assert all(r[2] is not None for r in rows)
    # ...and the gate's read returns it as live.
    ai = await _grant_rows(session, company_id, ["ai"])
    assert [(r.capability_key, r.source, r.team_id) for r in ai] == [("ai", "trial", None)]
    assert ai[0].expires_at is not None and ai[0].expires_at > datetime.now(UTC)

  async def test_does_not_seed_free_keys(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    assert await _grant_rows(session, company_id, ["cloud_backup", "org_lookup"]) == []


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
