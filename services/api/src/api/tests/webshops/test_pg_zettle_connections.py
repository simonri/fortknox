"""Port of tests/pg/zettle-connections.pg.test.ts (migrations 20260909100000_zettle_connections and
20260909100400_zettle_platform_parity): members reach their own company's connection, one active connection per company, an
organization active at one company at most, no way to delete one, webshop rows of platform zettle, and the writer-role gate.

Accounted's RLS policies are, in Fortknox (PLAN 4.1 step 4, 4.2): the SELECT policy is the CompanyScoped hook (company_scope),
the INSERT policy the kept aa_enforce_company_writer_role trigger. The missing DELETE policy was a grant of the database role:
here a member's one way to end a connection is the disconnect route, which flips the status."""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.user import User
from api.models.webshops import ZettleConnection
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, refused, seed_company
from api.tests.webshops.conftest import insert
from api.tests.webshops.test_zettle_routes import World
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TABLE = "zettle_connections"


def unique_org(label: str) -> str:
  return f"{label}-{uuid4()}"


async def connect(session: AsyncSession, s: Seeded, organization: str, status: str = "active") -> UUID:
  return await insert(session, TABLE, company_id=s.company_id, user_id=s.user_id, organization_uuid=organization, status=status)


class TestZettleConnections:
  async def test_a_member_can_insert_and_read_their_company_connection(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    organization = unique_org("member")
    async with as_user(session, s.user_id, s.company_id):
      await connect(session, s, organization)
    async with company_scope(session, s.user_id, s.company_id):
      rows = (await session.execute(select(ZettleConnection.status, ZettleConnection.organization_uuid))).all()
    assert [tuple(r) for r in rows] == [("active", organization)]

  async def test_a_non_member_sees_nothing_and_cannot_insert_for_a_foreign_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await connect(session, s, unique_org("foreign"))
    outsider = await seed_company(session)
    async with company_scope(session, outsider.user_id, s.company_id):
      assert (await session.execute(select(ZettleConnection.id))).all() == []
    async with as_user(session, outsider.user_id, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert(session, TABLE, company_id=s.company_id, user_id=outsider.user_id, organization_uuid=unique_org("intruder"), status="pending")
    assert refusal.sqlstate == "42501"

  async def test_only_one_active_connection_per_company_is_allowed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await connect(session, s, unique_org("org-one"))
    async with refused(session) as refusal:
      await connect(session, s, unique_org("org-two"))
    assert (refusal.sqlstate, refusal.constraint) == ("23505", "zettle_connections_one_active_per_company")

  async def test_an_organization_may_be_actively_connected_to_at_most_one_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    shared = unique_org("shared")
    await connect(session, a, shared)
    async with refused(session) as refusal:
      await connect(session, b, shared)
    assert (refusal.sqlstate, refusal.constraint) == ("23505", "zettle_connections_org_active_uniq")

  async def test_a_member_cannot_delete_a_connection_only_revoke_it(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = World(session, company, user, monkeypatch)
    connection = await world.connect()
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    assert [(r["id"], r["status"]) for r in await world.connections()] == [(connection, "revoked")]


class TestZettlePlatformParity:
  async def test_lets_webshop_rows_carry_platform_zettle(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint
          WHERE conname IN ('webshop_orders_platform_check', 'webshop_store_settings_platform_check') ORDER BY conname
        """)
      )
    ).all()
    assert [r.conname for r in rows] == ["webshop_orders_platform_check", "webshop_store_settings_platform_check"]
    for r in rows:
      for platform in ("'zettle'", "'shopify'", "'woocommerce'"):
        assert platform in r.definition

  async def test_refuses_a_viewer_who_tries_to_connect(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    async with as_user(session, viewer, s.company_id):
      async with refused(session, r"(?i)no write access to company"):
        await insert(session, TABLE, company_id=s.company_id, user_id=viewer, organization_uuid=unique_org("viewer"), status="pending")
