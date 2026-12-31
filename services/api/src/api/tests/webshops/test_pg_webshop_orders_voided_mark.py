"""Port of tests/pg/webshop-orders-voided-mark.pg.test.ts (migration 20261127101523_webshop_orders_voided_mark): an order the
store cancelled is voided (makulerad) through the manual mark, with manually_voided saying the mark books nothing. A member
voids and undoes it, the row freezes like any marked row while the sync still writes its status, and the check refuses a void
without its mark or with a verifikat. The member UPDATE policy is the CompanyScoped hook (company_scope); what the
mark-booked route itself writes is tested in test_order_book_and_mark.py."""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.webshops import WebshopOrder
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, refused, seed_company
from api.tests.webshops.conftest import insert, row
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VOID_IS_A_MARK = "webshop_orders_void_is_a_mark"
VOID = "manually_booked_at = now(), manually_voided = true"


async def cancelled_order(session: AsyncSession, s: Seeded) -> UUID:
  return await insert(
    session,
    "webshop_orders",
    company_id=s.company_id,
    user_id=s.user_id,
    platform="woocommerce",
    store_scope="butik.example.se",
    row_type="order",
    external_id=f"woo_void-{uuid4()}.example.se_order_1001",
    platform_order_id="1001",
    order_number="1001",
    status="cancelled",
    is_paid=True,
    order_date=date(2026, 11, 20),
    paid_date=date(2026, 11, 20),
    currency="SEK",
    total=Decimal(500),
    total_tax=Decimal(100),
    total_sek=Decimal(500),
    exchange_rate=Decimal(1),
    vat_breakdown=json.dumps([{"rate": 25, "net": 400, "tax": 100}]),
    payment_method="kco",
  )


async def change(session: AsyncSession, order_id: UUID, assignments: str, **params: Any) -> int:
  result = await session.execute(text(f"UPDATE webshop_orders SET {assignments} WHERE id = :id"), {"id": order_id, **params})
  return result.rowcount  # type: ignore[attr-defined]


async def member_change(session: AsyncSession, order_id: UUID, **values: Any) -> int:
  statement = update(WebshopOrder).where(WebshopOrder.id == order_id).values(**values)
  return (await session.execute(statement.execution_options(synchronize_session=False))).rowcount  # type: ignore[attr-defined]


async def refuse_void(session: AsyncSession, order_id: UUID, assignments: str, **params: Any) -> None:
  async with refused(session, VOID_IS_A_MARK) as refusal:
    await change(session, order_id, assignments, **params)
  assert refusal.sqlstate == "23514"


class TestVoidedMark:
  async def test_a_new_row_is_not_voided(self, session: AsyncSession) -> None:
    order_id = await cancelled_order(session, await seed_company(session))
    assert (await row(session, "webshop_orders", order_id))["manually_voided"] is False

  async def test_a_member_voids_a_cancelled_order_and_undoes_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await cancelled_order(session, s)
    async with company_scope(session, s.user_id, s.company_id):
      # What POST mark-booked with voided: true writes.
      mark = {"manually_booked_at": func.now(), "manually_booked_by": s.user_id, "manually_voided": True}
      assert await member_change(session, order_id, manually_booked_journal_entry_id=None, **mark) == 1
      marked = await row(session, "webshop_orders", order_id)
      assert (marked["manually_voided"], marked["manually_booked_by"]) == (True, s.user_id)

      # What DELETE mark-booked writes: the void is undone, the row stays.
      unmark = {"manually_booked_at": None, "manually_booked_by": None, "manually_voided": False}
      assert await member_change(session, order_id, manually_booked_journal_entry_id=None, **unmark) == 1
      rows = (await session.execute(select(WebshopOrder.manually_booked_at, WebshopOrder.manually_voided))).all()
      assert [tuple(r) for r in rows] == [(None, False)]

  async def test_a_voided_row_freezes_like_a_marked_one_but_still_takes_the_store_status_and_undoing_thaws_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await cancelled_order(session, s)
    await change(session, order_id, f"{VOID}, manually_booked_by = :u", u=s.user_id)

    # No money field moves under the mark.
    async with refused(session, r"(?i)financial fields are frozen"):
      await change(session, order_id, "total = 600.00")
    # The store's status still lands (the sync writes it on frozen rows).
    assert await change(session, order_id, "status = 'processing'") == 1

    await change(session, order_id, "manually_booked_at = NULL, manually_booked_by = NULL, manually_voided = false")
    assert await change(session, order_id, "total = 600.00, total_sek = 600.00") == 1

  async def test_refuses_a_void_without_the_mark_it_belongs_to(self, session: AsyncSession) -> None:
    order_id = await cancelled_order(session, await seed_company(session))
    await refuse_void(session, order_id, "manually_voided = true")

  async def test_refuses_a_void_that_links_a_verifikat_and_the_unmark_that_forgets_the_void(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await cancelled_order(session, s)
    entry_id = await insert_draft_journal_entry(session, s)
    await refuse_void(session, order_id, f"{VOID}, manually_booked_journal_entry_id = :je", je=entry_id)

    await change(session, order_id, VOID)
    await refuse_void(session, order_id, "manually_booked_at = NULL")

  async def test_refuses_a_booking_that_reaches_a_voided_row_after_the_void(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await cancelled_order(session, s)
    entry_id = await insert_draft_journal_entry(session, s)
    await change(session, order_id, VOID)
    await refuse_void(session, order_id, "journal_entry_id = :je", je=entry_id)
