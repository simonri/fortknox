"""Port of tests/pg/resolve-active-company-role.pg.test.ts (migration 20261012101000_resolve_active_company_role): both
resolvers also return the caller's role in the company they resolve, so the write guard needs no second
company_members read.

resolve_active_company() and resolve_active_company_gated(20) are api.companies.active_company's ports of the two
python_service RPCs (tenancy.api.01); each case of the TS `describe.each` runs against both.

- run (11 cases): the role on the same membership row as the company, for every role, on the preference and the
  fallback path; no company and no role for a non-member, an all-archived user and a frozen non-owner; the seat-gate
  fallback and the frozen owner; no row without a user (Accounted's service-role clients, here no app.current_user_id()).
  The divergence guard compared the RPC with current_active_company_id(), which RLS read; that helper is dropped
  (drop_rls_helper) and the request's company is get_active_company_id (RequestContext, PLAN 4.2), so the case asserts
  the two agree on the same stale-preference shape, as test_pg_resolve_active_company.py does.
- dropped (1 case): "keeps its grants, SECURITY DEFINER and pinned search_path" asserted the SQL functions' role grants
  and definition; Fortknox has no client database role (PLAN 4.1 step 4, DECISIONS platform.tests.01) and the
  resolvers are Python.
"""

from collections.abc import Awaitable, Callable
from uuid import UUID

import pytest
from api.companies.active_company import GatedActiveCompany, get_active_company_id, resolve_active_company, resolve_active_company_gated
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, set_active_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLES = ["owner", "admin", "member", "viewer"]
GRACE_DAYS = 20

type Resolver = Callable[[AsyncSession], Awaitable[GatedActiveCompany | None]]


async def _gated(session: AsyncSession) -> GatedActiveCompany | None:
  return await resolve_active_company_gated(session, GRACE_DAYS)


RESOLVERS: dict[str, Resolver] = {"resolve_active_company": resolve_active_company, "resolve_active_company_gated": _gated}


@pytest.fixture(params=list(RESOLVERS), ids=list(RESOLVERS))
def resolver(request: pytest.FixtureRequest) -> Resolver:
  return RESOLVERS[request.param]


async def resolve_as(session: AsyncSession, user_id: UUID, resolver: Resolver) -> GatedActiveCompany | None:
  async with as_user(session, user_id):
    return await resolver(session)


async def member_of(session: AsyncSession, user_id: UUID, role: str) -> UUID:
  """A new company where the user holds `role` (someone else owns it unless the user does)."""
  owner_id = user_id if role == "owner" else await insert_user(session)
  company_id = await insert_company(session, owner_id)
  await insert_company_member(session, company_id, owner_id, "owner")
  if role != "owner":
    await insert_company_member(session, company_id, user_id, role)
  return company_id


async def archive(session: AsyncSession, company_id: UUID) -> None:
  await step(session, text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company_id})


def shape(row: GatedActiveCompany | None) -> tuple[UUID | None, str | None, bool]:
  assert row is not None
  return row.company_id, row.role, row.used_fallback


class TestRoleColumn:
  @pytest.mark.parametrize("role", ROLES)
  async def test_returns_the_role_for_a_member_with_that_role_in_the_preferred_company(self, session: AsyncSession, resolver: Resolver, role: str) -> None:
    user_id = await insert_user(session)
    company_id = await member_of(session, user_id, role)
    await set_active_company(session, user_id, company_id)

    assert shape(await resolve_as(session, user_id, resolver)) == (company_id, role, False)

  @pytest.mark.parametrize("role", ROLES)
  async def test_returns_the_role_on_the_fallback_path_no_preference_row(self, session: AsyncSession, resolver: Resolver, role: str) -> None:
    user_id = await insert_user(session)
    company_id = await member_of(session, user_id, role)

    assert shape(await resolve_as(session, user_id, resolver)) == (company_id, role, True)

  async def test_pairs_the_role_with_the_preferred_company_not_with_the_first_membership(self, session: AsyncSession, resolver: Resolver) -> None:
    user_id = await insert_user(session)
    # Owner of the earliest membership (the fallback), viewer in the preferred one.
    owned = await member_of(session, user_id, "owner")
    await step(
      session,
      text("UPDATE company_members SET created_at = now() - interval '1 day' WHERE company_id = :c AND user_id = :u"),
      {"c": owned, "u": user_id},
    )
    viewing = await member_of(session, user_id, "viewer")
    await set_active_company(session, user_id, viewing)

    assert shape(await resolve_as(session, user_id, resolver)) == (viewing, "viewer", False)

  async def test_returns_no_role_for_a_non_member_whatever_the_preference_points_at(self, session: AsyncSession, resolver: Resolver) -> None:
    user_id = await insert_user(session)
    foreign = await member_of(session, await insert_user(session), "owner")
    await set_active_company(session, user_id, foreign)

    assert shape(await resolve_as(session, user_id, resolver)) == (None, None, True)

  async def test_skips_an_archived_preferred_company_and_takes_the_role_from_the_live_fallback(self, session: AsyncSession, resolver: Resolver) -> None:
    user_id = await insert_user(session)
    archived = await member_of(session, user_id, "viewer")
    alive = await member_of(session, user_id, "admin")
    await archive(session, archived)
    await set_active_company(session, user_id, archived)

    assert shape(await resolve_as(session, user_id, resolver)) == (alive, "admin", True)

  async def test_returns_no_role_when_every_membership_is_in_an_archived_company(self, session: AsyncSession, resolver: Resolver) -> None:
    user_id = await insert_user(session)
    archived = await member_of(session, user_id, "owner")
    await archive(session, archived)
    await set_active_company(session, user_id, archived)

    company_id, role, _ = shape(await resolve_as(session, user_id, resolver))
    assert (company_id, role) == (None, None)

  async def test_returns_no_row_without_a_user_service_role_clients(self, session: AsyncSession, resolver: Resolver) -> None:
    assert await resolver(session) is None

  async def test_still_agrees_with_the_request_active_company_on_the_company(self, session: AsyncSession, resolver: Resolver) -> None:
    user_id = await insert_user(session)
    await member_of(session, user_id, "member")
    await set_active_company(session, user_id, await member_of(session, await insert_user(session), "owner"))  # stale

    async with as_user(session, user_id):
      row = await resolver(session)
      scoped = await get_active_company_id(session, user_id)
    assert row is not None
    assert row.company_id == scoped


async def freeze(session: AsyncSession, company_id: UUID) -> None:
  await step(session, text("UPDATE capability_grants SET expires_at = now() - interval '25 days' WHERE company_id = :c"), {"c": company_id})


class TestGatedRoleUnderTheSeatGate:
  async def test_a_frozen_non_owner_gets_no_company_and_no_role(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await member_of(session, user_id, "member")
    await freeze(session, company_id)
    await set_active_company(session, user_id, company_id)

    company, role, _ = shape(await resolve_as(session, user_id, _gated))
    assert (company, role) == (None, None)

  async def test_a_frozen_non_owner_falls_back_to_an_accessible_company_with_that_membership_role(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    frozen = await member_of(session, user_id, "admin")
    await freeze(session, frozen)
    owned = await member_of(session, user_id, "owner")
    await set_active_company(session, user_id, frozen)

    assert shape(await resolve_as(session, user_id, _gated)) == (owned, "owner", True)

  async def test_an_owner_of_a_frozen_company_still_resolves_it_as_owner(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await member_of(session, user_id, "owner")
    await freeze(session, company_id)
    await set_active_company(session, user_id, company_id)

    assert shape(await resolve_as(session, user_id, _gated)) == (company_id, "owner", False)
