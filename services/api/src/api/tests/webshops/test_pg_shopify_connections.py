"""Port of tests/pg/shopify-connections.pg.test.ts (migration 20260808150000_shopify_connections): members reach their own
company's connection, one active connection per company, a store active at one company at most, and no way to delete one.

Accounted's RLS policies are, in Fortknox (PLAN 4.1 step 4, 4.2): the SELECT policy is the CompanyScoped hook (company_scope),
the INSERT policy the kept aa_enforce_company_writer_role trigger. The missing DELETE policy was a grant of the database role:
here a member's one way to end a connection is the disconnect route, which flips the status. The viewer and UPDATE halves of
the policies are in test_webshops_tenancy_scope.py. Accounted's withUserContext is `as_user`."""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.user import User
from api.models.webshops import ShopifyConnection
from api.settings import settings
from api.tests.fixtures.pg import Seeded, as_user, refused, seed_company
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.test_shopify_routes import World
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TABLE = "shopify_connections"


def unique_shop(label: str) -> str:
  return f"{label}-{uuid4()}.myshopify.com"


async def connect(session: AsyncSession, s: Seeded, shop: str, status: str = "active") -> UUID:
  return await insert(session, TABLE, company_id=s.company_id, user_id=s.user_id, shop_domain=shop, status=status)


class TestShopifyConnections:
  async def test_a_member_can_insert_and_read_their_company_connection(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    shop = unique_shop("member")
    async with as_user(session, s.user_id, s.company_id):
      await connect(session, s, shop)
    async with company_scope(session, s.user_id, s.company_id):
      rows = (await session.execute(select(ShopifyConnection.status, ShopifyConnection.shop_domain))).all()
    assert [tuple(r) for r in rows] == [("active", shop)]

  async def test_a_non_member_sees_nothing_and_cannot_insert_for_a_foreign_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await connect(session, s, unique_shop("foreign"))
    outsider = await seed_company(session)
    async with company_scope(session, outsider.user_id, s.company_id):
      assert (await session.execute(select(ShopifyConnection.id))).all() == []
    async with as_user(session, outsider.user_id, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert(session, TABLE, company_id=s.company_id, user_id=outsider.user_id, shop_domain=unique_shop("intruder"), status="pending")
    assert refusal.sqlstate == "42501"

  async def test_only_one_active_connection_per_company_is_allowed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await connect(session, s, unique_shop("shop-one"))
    async with refused(session) as refusal:
      await connect(session, s, unique_shop("shop-two"))
    assert (refusal.sqlstate, refusal.constraint) == ("23505", "shopify_connections_one_active_per_company")

  async def test_a_store_may_be_actively_connected_to_at_most_one_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    shared = unique_shop("shared")
    await connect(session, a, shared)
    async with refused(session) as refusal:
      await connect(session, b, shared)
    assert (refusal.sqlstate, refusal.constraint) == ("23505", "shopify_connections_shop_active_uniq")
    # A revoked row for the same store is fine (history is kept).
    revoked = await connect(session, b, shared, "revoked")
    assert (await row(session, TABLE, revoked))["status"] == "revoked"

  async def test_a_member_cannot_delete_a_connection_revoke_is_a_status_flip(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "test-key")
    world = World(session, company, user, monkeypatch)
    connection = await world.connect()
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    assert [(r["id"], r["status"]) for r in await world.connections()] == [(connection, "revoked")]
