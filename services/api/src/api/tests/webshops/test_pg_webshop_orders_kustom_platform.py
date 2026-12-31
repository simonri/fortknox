"""Port of tests/pg/webshop-orders-kustom-platform.pg.test.ts (migration 20261123173800_webshop_orders_kustom_platform): both
platform CHECK constraints take 'kustom', the platform a Kustom settlement file's rows carry, and still refuse a platform
nobody writes. The member's RLS read is the CompanyScoped hook (company_scope)."""

import json
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.webshops import WebshopOrder
from api.tests.fixtures.pg import Seeded, as_user, refused, seed_company
from api.tests.webshops.conftest import insert, row
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def kustom_row(session: AsyncSession, s: Seeded, platform: str = "kustom") -> UUID:
  merchant = f"M-{uuid4()}"
  return await insert(
    session,
    "webshop_orders",
    company_id=s.company_id,
    user_id=s.user_id,
    platform=platform,
    store_scope=merchant,
    store_label=f"Kustom {merchant}",
    row_type="order",
    external_id=f"kustom_{merchant}_capture_cap-1",
    platform_order_id="order-1",
    order_number="REFA",
    status="paid",
    is_paid=True,
    order_date=date(2026, 11, 17),
    paid_date=date(2026, 11, 18),
    currency="SEK",
    total=Decimal(1250),
    total_tax=Decimal(250),
    total_sek=Decimal(1250),
    exchange_rate=Decimal(1),
    vat_breakdown=json.dumps([{"rate": 25, "net": 1000, "tax": 250}]),
    payment_method="kustom",
    payment_method_title="Kustom",
    gateway_reference="PAY123",
  )


class TestKustomPlatform:
  async def test_webshop_orders_takes_a_kustom_row_which_a_member_then_reads(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await kustom_row(session, s)
    assert (await row(session, "webshop_orders", order_id))["platform"] == "kustom"
    async with company_scope(session, s.user_id, s.company_id):
      rows = (await session.execute(select(WebshopOrder.platform, WebshopOrder.paid_date))).all()
      assert [tuple(r) for r in rows] == [("kustom", date(2026, 11, 18))]

  async def test_webshop_orders_still_refuses_a_platform_nobody_writes(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "webshop_orders_platform_check") as refusal:
      await kustom_row(session, s, "amazon")
    assert refusal.sqlstate == "23514"

  async def test_webshop_store_settings_takes_a_kustom_store_so_its_payment_account_can_be_mapped(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      settings_id = await insert(
        session,
        "webshop_store_settings",
        company_id=s.company_id,
        user_id=s.user_id,
        platform="kustom",
        store_scope=f"M-{uuid4()}",
        payment_method_account_map=json.dumps({"kustom": {"mode": "book", "account": "1686"}}),
      )
    assert (await row(session, "webshop_store_settings", settings_id))["platform"] == "kustom"
