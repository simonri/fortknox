"""Port of tests/pg/dashboard-nav-flags-rpc.pg.test.ts (migrations 20260826120000 and the zettle follow-up), against
api.common.dashboard_nav_flags.get_dashboard_nav_flags, the Python port of the RPC.

The TS case 'grants EXECUTE to authenticated but not anon' asserted grants only; Fortknox has no such roles (the API
is the only database client), so it is dropped under PLAN 4.1 step 4. The RLS case runs against the membership check
that replaces RLS.
"""

from uuid import UUID

import pytest
from api.common.dashboard_nav_flags import DashboardNavFlagsRow, get_dashboard_nav_flags
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def flags_as(session: AsyncSession, user_id: UUID, company_id: UUID) -> DashboardNavFlagsRow:
  async with as_user(session, user_id):
    return await get_dashboard_nav_flags(session, company_id)


async def insert_trip(session: AsyncSession, company_id: UUID, user_id: UUID, km: str = "12.5") -> None:
  await session.execute(
    text("""
      INSERT INTO mileage_trips (company_id, user_id, trip_date, distance_km, from_location, to_location, purpose)
      VALUES (:c, :u, '2026-08-01', CAST(:km AS numeric), 'Kontoret', 'Kund AB', 'Kundbesök')
    """),
    {"c": company_id, "u": user_id, "km": km},
  )


class TestGetDashboardNavFlags:
  async def test_is_false_false_for_a_fresh_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    assert await flags_as(session, seeded.user_id, seeded.company_id) == DashboardNavFlagsRow(False, False)

  async def test_flips_has_webshop_on_an_active_woocommerce_connection_not_on_a_pending_one(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(
      text("INSERT INTO woocommerce_connections (company_id, user_id, store_url, status) VALUES (:c, :u, :url, 'pending')"),
      # Unique per run: the active-connection unique index is on the store URL.
      {"c": seeded.company_id, "u": seeded.user_id, "url": f"https://nav-flags-{str(seeded.company_id)[:8]}.example.se"},
    )
    assert (await flags_as(session, seeded.user_id, seeded.company_id)).has_webshop is False

    # Active requires stored keys + browser confirmation (CHECK, 20260907143000).
    await session.execute(
      text("""
        UPDATE woocommerce_connections
           SET status = 'active', consumer_key_encrypted = 'enc:k', consumer_secret_encrypted = 'enc:s',
               browser_confirmed_at = now()
         WHERE company_id = :c
      """),
      {"c": seeded.company_id},
    )
    assert (await flags_as(session, seeded.user_id, seeded.company_id)).has_webshop is True

  async def test_flips_has_webshop_on_an_active_shopify_connection(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(
      text("INSERT INTO shopify_connections (company_id, user_id, shop_domain, status) VALUES (:c, :u, :d, 'active')"),
      {"c": seeded.company_id, "u": seeded.user_id, "d": f"nav-flags-{str(seeded.company_id)[:8]}.myshopify.com"},
    )
    assert (await flags_as(session, seeded.user_id, seeded.company_id)).has_webshop is True

  async def test_flips_has_webshop_on_an_active_zettle_connection(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(
      text("INSERT INTO zettle_connections (company_id, user_id, organization_uuid, status) VALUES (:c, :u, :o, 'active')"),
      {"c": seeded.company_id, "u": seeded.user_id, "o": f"nav-flags-zettle-{seeded.company_id}"},
    )
    assert (await flags_as(session, seeded.user_id, seeded.company_id)).has_webshop is True

  async def test_flips_has_mileage_trips_on_any_mileage_trip(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_trip(session, seeded.company_id, seeded.user_id)
    assert await flags_as(session, seeded.user_id, seeded.company_id) == DashboardNavFlagsRow(False, True)

  async def test_a_member_of_another_company_sees_false_false_for_this_one(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_trip(session, seeded.company_id, seeded.user_id, "3")
    outsider = await insert_user(session)
    other_company = await insert_company(session, outsider)
    await insert_company_member(session, other_company, outsider)

    assert await flags_as(session, seeded.user_id, seeded.company_id) == DashboardNavFlagsRow(False, True)
    assert await flags_as(session, outsider, seeded.company_id) == DashboardNavFlagsRow(False, False)
