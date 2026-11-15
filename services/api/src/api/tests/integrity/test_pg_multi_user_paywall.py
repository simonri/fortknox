"""Port of tests/pg/multi-user-paywall.pg.test.ts (migration 20260901081417_multi_user_paywall.sql): the multi-user
seat gate.

- seed_trial_capability_grants() (kept trigger on companies) seeds the eighth key ('multi_user'): runs.
- company_multi_user_ok(company, grace_days), company_multi_user_state (20260901083726 hardening), their membership
  guard (20260901091752) and resolve_active_company_gated(grace_days) are tenancy's python_service RPCs
  (api.companies.service stubs): needs_stub. Accounted's byrå auto-grant case is split: its first half (the kept
  trg_seed_byra_team_multi_user trigger writes the standing team grant) runs now, its second half reads
  company_multi_user_state and waits.

TS twin: lib/entitlements/multi-user-state.ts. Accounted's getPool() calls are the trusted server path (no user);
withUserContext is as_user.
"""

from uuid import UUID

import pytest
from api.companies.service import GatedActiveCompany, company_multi_user_ok, company_multi_user_state, resolve_active_company_gated
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GRACE_DAYS = 20

MULTI_USER_OK = pytest.mark.needs_stub("api.companies.service.company_multi_user_ok")
MULTI_USER_STATE = pytest.mark.needs_stub("api.companies.service.company_multi_user_state")
RESOLVE_GATED = pytest.mark.needs_stub("api.companies.service.resolve_active_company_gated")


async def set_multi_user_expiry(session: AsyncSession, company_id: UUID, interval: str) -> None:
  # Push every grant on the company into the past/future in one stroke, so a freshly trial-seeded company can be
  # placed in grace or frozen.
  await session.execute(
    text("UPDATE capability_grants SET expires_at = now() + CAST(CAST(:i AS text) AS interval) WHERE company_id = :c"),
    {"c": company_id, "i": interval},
  )


async def multi_user_ok(session: AsyncSession, company_id: UUID) -> bool:
  return await company_multi_user_ok(session, company_id, GRACE_DAYS)


async def set_active_preference(session: AsyncSession, user_id: UUID, company_id: UUID | None) -> None:
  await session.execute(
    text("""
      INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
      ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
    """),
    {"u": user_id, "c": company_id},
  )


async def resolve_gated_as(session: AsyncSession, user_id: UUID) -> GatedActiveCompany | None:
  async with as_user(session, user_id):
    return await resolve_active_company_gated(session, GRACE_DAYS)


async def new_company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  return user_id, await insert_company(session, user_id)


async def insert_byra_team(session: AsyncSession, user_id: UUID) -> UUID:
  return await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('PG Byrå Auto', :u, 'byra') RETURNING id", u=user_id)


async def delete_company_grants(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})


class TestTrialSeeding:
  async def test_a_new_company_is_trial_seeded_with_multi_user_among_the_paid_keys(self, session: AsyncSession) -> None:
    _, company_id = await new_company(session)
    rows = (
      await session.execute(
        text("SELECT capability_key, source FROM capability_grants WHERE company_id = :c AND capability_key = 'multi_user'"),
        {"c": company_id},
      )
    ).all()
    assert len(rows) == 1
    assert rows[0].source == "trial"


class TestCompanyMultiUserOk:
  @MULTI_USER_OK
  async def test_true_while_the_trial_grant_is_active(self, session: AsyncSession) -> None:
    _, company_id = await new_company(session)
    assert await multi_user_ok(session, company_id) is True

  @MULTI_USER_OK
  async def test_true_during_the_grace_window_lapsed_5_days_ago(self, session: AsyncSession) -> None:
    _, company_id = await new_company(session)
    await set_multi_user_expiry(session, company_id, "-5 days")
    assert await multi_user_ok(session, company_id) is True

  @MULTI_USER_OK
  async def test_false_once_the_lapse_is_older_than_the_grace_window_25_days(self, session: AsyncSession) -> None:
    _, company_id = await new_company(session)
    await set_multi_user_expiry(session, company_id, "-25 days")
    assert await multi_user_ok(session, company_id) is False

  @MULTI_USER_OK
  async def test_false_when_the_company_has_no_multi_user_grants_at_all(self, session: AsyncSession) -> None:
    _, company_id = await new_company(session)
    await delete_company_grants(session, company_id)
    assert await multi_user_ok(session, company_id) is False

  @MULTI_USER_OK
  async def test_a_team_scoped_grant_covers_the_team_companies_byra_partner_shape(self, session: AsyncSession) -> None:
    user_id, company_id = await new_company(session)
    team_id = await scalar(session, "INSERT INTO teams (name, created_by) VALUES ('PG Byrå', :u) RETURNING id", u=user_id)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": company_id})
    await set_multi_user_expiry(session, company_id, "-25 days")  # company-scoped: frozen
    await session.execute(
      text("INSERT INTO capability_grants (team_id, capability_key, source, expires_at) VALUES (:t, 'multi_user', 'manual', NULL)"),
      {"t": team_id},
    )
    assert await multi_user_ok(session, company_id) is True


class TestCompanyMultiUserState:
  @MULTI_USER_STATE
  async def test_entitled_while_a_grant_is_active_grace_with_the_deadline_after_a_lapse_frozen_past_it(self, session: AsyncSession) -> None:
    _, company_id = await new_company(session)
    assert (await company_multi_user_state(session, company_id, GRACE_DAYS)).state == "entitled"

    await set_multi_user_expiry(session, company_id, "-5 days")
    grace = await company_multi_user_state(session, company_id, GRACE_DAYS)
    assert grace.state == "grace"
    assert grace.grace_ends_at is not None

    await set_multi_user_expiry(session, company_id, "-25 days")
    frozen = await company_multi_user_state(session, company_id, GRACE_DAYS)
    assert frozen.state == "frozen"
    assert frozen.grace_ends_at is None

  @MULTI_USER_STATE
  async def test_frozen_with_no_rows_at_all_never_granted(self, session: AsyncSession) -> None:
    _, company_id = await new_company(session)
    await delete_company_grants(session, company_id)
    assert (await company_multi_user_state(session, company_id, GRACE_DAYS)).state == "frozen"

  async def test_a_byra_team_is_auto_granted_multi_user_on_creation(self, session: AsyncSession) -> None:
    # First half of Accounted's 'a byrå team is auto-granted multi_user on creation, entitling its client companies':
    # the kept trg_seed_byra_team_multi_user trigger writes the standing team grant.
    user_id = await insert_user(session)
    team_id = await insert_byra_team(session, user_id)
    grants = (
      await session.execute(
        text("SELECT 1 FROM capability_grants WHERE team_id = :t AND capability_key = 'multi_user' AND expires_at IS NULL"),
        {"t": team_id},
      )
    ).all()
    assert len(grants) == 1

  @MULTI_USER_STATE
  async def test_a_byra_team_grant_entitles_its_client_companies(self, session: AsyncSession) -> None:
    # Second half: a client company under the team is entitled with ZERO company-scoped rows (byrå companies get no
    # trial: 20260826130300).
    user_id = await insert_user(session)
    team_id = await insert_byra_team(session, user_id)
    company_id = await insert_company(session, user_id)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": company_id})
    await delete_company_grants(session, company_id)
    assert (await company_multi_user_state(session, company_id, GRACE_DAYS)).state == "entitled"


class TestMembershipGuardOnTheEntitlementHelpers:
  @MULTI_USER_OK
  @MULTI_USER_STATE
  async def test_a_non_member_cannot_read_another_company_state(self, session: AsyncSession) -> None:
    owner_id, company_id = await new_company(session)
    stranger_id = await insert_user(session)
    await insert_company_member(session, company_id, owner_id, "owner")

    async with as_user(session, stranger_id):
      assert await company_multi_user_ok(session, company_id, GRACE_DAYS) is False
      # The trial grant is active, but a stranger must not learn that: state and grace deadline come back None.
      state = await company_multi_user_state(session, company_id, GRACE_DAYS)
      assert state.state is None
      assert state.grace_ends_at is None

  @MULTI_USER_STATE
  async def test_a_member_reads_their_own_company_state_normally(self, session: AsyncSession) -> None:
    owner_id, company_id = await new_company(session)
    member_id = await insert_user(session)
    await insert_company_member(session, company_id, owner_id, "owner")
    await insert_company_member(session, company_id, member_id, "member")

    async with as_user(session, member_id):
      assert (await company_multi_user_state(session, company_id, GRACE_DAYS)).state == "entitled"

  @MULTI_USER_OK
  async def test_clamps_the_grace_window_a_huge_grace_days_cannot_widen_the_probe(self, session: AsyncSession) -> None:
    owner_id, company_id = await new_company(session)
    await insert_company_member(session, company_id, owner_id, "owner")
    await set_multi_user_expiry(session, company_id, "-25 days")
    # 25-day-old lapse: frozen at the clamped 20-day window even when the caller asks for 1000 days.
    assert await company_multi_user_ok(session, company_id, 1000) is False


class TestResolveActiveCompanyGated:
  @RESOLVE_GATED
  async def test_an_owner_resolves_their_frozen_company_owners_are_never_locked_out(self, session: AsyncSession) -> None:
    owner_id, company_id = await new_company(session)
    await insert_company_member(session, company_id, owner_id, "owner")
    await set_multi_user_expiry(session, company_id, "-25 days")
    await set_active_preference(session, owner_id, company_id)

    row = await resolve_gated_as(session, owner_id)
    assert row is not None
    assert row.company_id == company_id
    assert row.used_fallback is False
    assert row.has_locked_membership is False

  @RESOLVE_GATED
  async def test_a_non_owner_with_only_a_frozen_membership_resolves_nothing_and_is_reported_locked(self, session: AsyncSession) -> None:
    owner_id, company_id = await new_company(session)
    member_id = await insert_user(session)
    await insert_company_member(session, company_id, owner_id, "owner")
    await insert_company_member(session, company_id, member_id, "member")
    await set_multi_user_expiry(session, company_id, "-25 days")
    await set_active_preference(session, member_id, company_id)

    row = await resolve_gated_as(session, member_id)
    assert row is not None
    assert row.company_id is None
    assert row.has_locked_membership is True

  @RESOLVE_GATED
  async def test_a_non_owner_still_resolves_during_the_grace_window(self, session: AsyncSession) -> None:
    owner_id, company_id = await new_company(session)
    member_id = await insert_user(session)
    await insert_company_member(session, company_id, owner_id, "owner")
    await insert_company_member(session, company_id, member_id, "admin")
    await set_multi_user_expiry(session, company_id, "-5 days")
    await set_active_preference(session, member_id, company_id)

    row = await resolve_gated_as(session, member_id)
    assert row is not None
    assert row.company_id == company_id
    assert row.has_locked_membership is False

  @RESOLVE_GATED
  async def test_a_stale_preference_at_a_frozen_company_falls_back_to_an_accessible_one(self, session: AsyncSession) -> None:
    owner_id, frozen_co = await new_company(session)
    user_id = await insert_user(session)
    await insert_company_member(session, frozen_co, owner_id, "owner")
    await insert_company_member(session, frozen_co, user_id, "member")
    await set_multi_user_expiry(session, frozen_co, "-25 days")
    owned_co = await insert_company(session, user_id)
    await insert_company_member(session, owned_co, user_id, "owner")
    await set_active_preference(session, user_id, frozen_co)

    row = await resolve_gated_as(session, user_id)
    assert row is not None
    assert row.company_id == owned_co
    # used_fallback=True is what makes the middleware persist the accessible company back to user_preferences (the
    # write-back signal), so the active company converges on the same answer.
    assert row.used_fallback is True
    assert row.has_locked_membership is False
