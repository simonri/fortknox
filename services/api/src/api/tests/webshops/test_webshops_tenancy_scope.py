"""The webshop tables' access policies that the ported pg tests (test_pg_*.py) leave out: a viewer reads and writes nothing, a
stranger's update reaches no row. These cases close the module's db_objects policy rows.

- members read (USING company_id IN user_company_ids()): the CompanyScoped hook (company_scope).
- members insert / members update (WITH CHECK ... AND the caller may write): the kept aa_enforce_company_writer_role trigger.

stripe_payment_events and stripe_payouts have a read policy only: test_pg_stripe_integration.py."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.webshops import ShopifyConnection, StripeConnection, WebshopOrder, WebshopStoreSetting, WoocommerceConnection, ZettleConnection
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company
from api.tests.webshops.conftest import insert
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True, slots=True)
class Table:
  model: Any
  columns: Callable[[], dict[str, Any]]

  @property
  def name(self) -> str:
    return self.model.__tablename__


TABLES = (
  Table(ShopifyConnection, lambda: {"shop_domain": f"{uuid4()}.myshopify.com", "status": "pending"}),
  Table(StripeConnection, lambda: {"status": "pending"}),
  Table(WoocommerceConnection, lambda: {"store_url": f"https://{uuid4()}.example.se", "status": "pending"}),
  Table(ZettleConnection, lambda: {"organization_uuid": str(uuid4()), "status": "pending"}),
  Table(WebshopStoreSetting, lambda: {"platform": "shopify", "store_scope": f"{uuid4()}.myshopify.com"}),
  Table(
    WebshopOrder,
    lambda: {
      "platform": "shopify",
      "store_scope": "butik.myshopify.com",
      "external_id": str(uuid4()),
      "platform_order_id": "9",
      "order_number": "9",
      "status": "pending",
      "order_date": date(2026, 8, 1),
      "currency": "SEK",
      "total": Decimal(100),
    },
  ),
)


@pytest.fixture(params=TABLES, ids=lambda table: table.name)
def table(request: pytest.FixtureRequest) -> Table:
  return request.param


class TestWebshopPolicies:
  async def test_members_read_the_companys_rows_and_another_company_sees_none(self, session: AsyncSession, table: Table) -> None:
    s, other = await seed_company(session), await seed_company(session)
    row_id = await insert(session, table.name, company_id=s.company_id, user_id=s.user_id, **table.columns())
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")

    async def ids(user_id: UUID, company_id: UUID) -> list[UUID]:
      async with company_scope(session, user_id, company_id):
        return list((await session.execute(select(table.model.id))).scalars())

    assert await ids(s.user_id, s.company_id) == [row_id]
    assert await ids(viewer, s.company_id) == [row_id]
    assert await ids(other.user_id, other.company_id) == []

  async def test_a_member_updates_and_a_viewer_neither_inserts_nor_updates(self, session: AsyncSession, table: Table) -> None:
    s = await seed_company(session)
    row_id = await insert(session, table.name, company_id=s.company_id, user_id=s.user_id, **table.columns())
    member, viewer = await insert_user(session), await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")
    await insert_company_member(session, s.company_id, viewer, "viewer")
    touch, params = text(f"UPDATE {table.name} SET updated_at = now() WHERE id = :id"), {"id": row_id}
    async with as_user(session, member, s.company_id):
      assert (await session.execute(touch, params)).rowcount == 1  # type: ignore[attr-defined]
    async with as_user(session, viewer, s.company_id):
      async with refused(session, "row-level security") as update_refusal:
        await session.execute(touch, params)
      async with refused(session, "row-level security") as insert_refusal:
        await insert(session, table.name, company_id=s.company_id, user_id=viewer, **table.columns())
    assert (update_refusal.sqlstate, insert_refusal.sqlstate) == ("42501", "42501")

  async def test_a_strangers_insert_is_refused_and_their_update_reaches_no_row(self, session: AsyncSession, table: Table) -> None:
    s, other = await seed_company(session), await seed_company(session)
    row_id = await insert(session, table.name, company_id=s.company_id, user_id=s.user_id, **table.columns())
    async with as_user(session, other.user_id, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert(session, table.name, company_id=s.company_id, user_id=other.user_id, **table.columns())
    assert refusal.sqlstate == "42501"
    touch = update(table.model).where(table.model.id == row_id).values(user_id=other.user_id).execution_options(synchronize_session=False)
    async with company_scope(session, other.user_id, other.company_id):
      assert (await session.execute(touch)).rowcount == 0  # type: ignore[attr-defined]
