"""Port of tests/pg/sales-orders.pg.test.ts (invoicing.tests.02) on the migrated database: the kundorder schema,
generate_sales_order_number (api.sales_orders.numbering), sales_order_invoiced_quantities (api.sales_orders.load), the
over-invoicing and quantity-floor triggers, and the completion maintenance (the kept refresh_sales_order_completion).

Accounted's caller roles become session contexts (DECISIONS 2026-11-15 JWT role mapping): `withUserContext` is
`as_user`, a superuser pool write is the test session's statement. Mapped as PLAN 4.1 step 4 and 4.2 drop RLS:
- "isolates orders and lines by company" reads through company_scope (the CompanyScoped hook); the RPC half calls
  sales_order_invoiced_quantities as the stranger, whose user filter stands in for the RLS a SECURITY INVOKER read had.
- the viewer write case is the aa_enforce_company_writer_role trigger, which carries RLS's "no write access" message.
- "refuses an anon-shaped caller (role claim, no sub)" is not ported: there is no anonymous database caller
  (DECISIONS banking.tests.01).
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.invoicing import SalesOrder, SalesOrderItem
from api.parties.rpc import RpcError
from api.sales_orders.load import sales_order_invoiced_quantities
from api.sales_orders.numbering import generate_sales_order_number
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_settings(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c) ON CONFLICT (company_id) DO NOTHING"), {"u": user_id, "c": company_id}
  )


async def insert_customer(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Testbrand AB', 'swedish_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  return customer_id


async def insert_order(session: AsyncSession, company_id: UUID, user_id: UUID, customer_id: UUID, status: str = "confirmed") -> UUID:
  order_id = uuid4()
  await session.execute(
    text("INSERT INTO sales_orders (id, company_id, user_id, customer_id, status, order_date) VALUES (:id, :c, :u, :cu, :s, '2026-09-01')"),
    {"id": order_id, "c": company_id, "u": user_id, "cu": customer_id, "s": status},
  )
  return order_id


async def insert_order_item(session: AsyncSession, company_id: UUID, order_id: UUID, quantity: int, *, line_type: str = "product", sort_order: int = 0) -> UUID:
  item_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO sales_order_items (id, company_id, sales_order_id, sort_order, line_type, description, quantity, unit, unit_price, vat_rate, line_total)
      VALUES (:id, :c, :o, :so, :lt, 'Konsulttimmar', :q, 'tim', 1000, 25, :total)
    """),
    {"id": item_id, "c": company_id, "o": order_id, "so": sort_order, "lt": line_type, "q": quantity, "total": quantity * 1000},
  )
  return item_id


async def insert_invoice(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  customer_id: UUID,
  *,
  status: str = "draft",
  sales_order_id: UUID | None = None,
  credited_invoice_id: UUID | None = None,
) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, currency, subtotal, vat_amount, total,
         vat_treatment, vat_rate, moms_ruta, status, sales_order_id, credited_invoice_id)
      VALUES (:id, :u, :c, :cu, NULL, 'invoice', '2026-09-01', '2026-10-01', 'SEK', 1000, 250, 1250,
              'standard_25', 25, '10', :s, :so, :cr)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "cu": customer_id, "s": status, "so": sales_order_id, "cr": credited_invoice_id},
  )
  return invoice_id


async def insert_invoice_item(session: AsyncSession, invoice_id: UUID, quantity: int, sales_order_item_id: UUID | None) -> UUID:
  item_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_items (id, invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount, sales_order_item_id)
      VALUES (:id, :i, 0, 'Konsulttimmar', :q, 'tim', 1000, :total, 25, :vat, :soi)
    """),
    {"id": item_id, "i": invoice_id, "q": quantity, "total": quantity * 1000, "vat": quantity * 250, "soi": sales_order_item_id},
  )
  return item_id


async def order_status(session: AsyncSession, order_id: UUID) -> Any:
  return (await session.execute(text("SELECT status, completed_at FROM sales_orders WHERE id = :id"), {"id": order_id})).one()


async def invoiced_qty(session: AsyncSession, order_id: UUID, item_id: UUID) -> float:
  rows = await sales_order_invoiced_quantities(session, [str(order_id)])
  return float(next((r["invoiced_qty"] for r in rows if r["sales_order_item_id"] == item_id), 0))


async def seed_order_with_line(session: AsyncSession, quantity: int = 10) -> dict[str, UUID]:
  s = await seed_company(session)
  await seed_settings(session, s.company_id, s.user_id)
  customer_id = await insert_customer(session, s.company_id, s.user_id)
  order_id = await insert_order(session, s.company_id, s.user_id, customer_id, "confirmed")
  item_id = await insert_order_item(session, s.company_id, order_id, quantity)
  return {"user_id": s.user_id, "company_id": s.company_id, "customer_id": customer_id, "order_id": order_id, "item_id": item_id}


async def refresh_completion(session: AsyncSession, order_id: UUID) -> None:
  await session.execute(text("SELECT public.refresh_sales_order_completion(:id)"), {"id": order_id})


class TestGenerateSalesOrderNumber:
  async def test_assigns_or_n_sequentially_is_idempotent_and_advances_the_counter_once_per_order(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_settings(session, s.company_id, s.user_id)
    customer_id = await insert_customer(session, s.company_id, s.user_id)
    o1 = await insert_order(session, s.company_id, s.user_id, customer_id, "draft")
    o2 = await insert_order(session, s.company_id, s.user_id, customer_id, "draft")

    assert await generate_sales_order_number(session, s.company_id, o1) == "OR-1"
    assert await generate_sales_order_number(session, s.company_id, o1) == "OR-1"
    assert await generate_sales_order_number(session, s.company_id, o2) == "OR-2"

    assert await scalar(session, "SELECT next_sales_order_number FROM company_settings WHERE company_id = :c", c=s.company_id) == 3

  async def test_refuses_a_signed_in_caller_who_is_not_a_member_of_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_settings(session, s.company_id, s.user_id)
    customer_id = await insert_customer(session, s.company_id, s.user_id)
    order_id = await insert_order(session, s.company_id, s.user_id, customer_id, "draft")
    outsider = await seed_company(session)

    async with as_user(session, outsider.user_id):
      with pytest.raises(RpcError, match="(?i)unauthorized") as raised:
        await generate_sales_order_number(session, s.company_id, order_id)
    assert raised.value.code == "42501"

    assert await scalar(session, "SELECT order_number FROM sales_orders WHERE id = :id", id=order_id) is None


class TestSalesOrdersCompanyIsolation:
  async def test_isolates_orders_and_lines_by_company(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session)
    stranger = await insert_user(session)

    async def visible(user_id: UUID) -> dict[str, int]:
      async with company_scope(session, user_id, o["company_id"]):
        orders = (await session.execute(select(SalesOrder.id).where(SalesOrder.id == o["order_id"]))).all()
        items = (await session.execute(select(SalesOrderItem.id).where(SalesOrderItem.id == o["item_id"]))).all()
      return {"orders": len(orders), "items": len(items)}

    assert await visible(o["user_id"]) == {"orders": 1, "items": 1}
    assert await visible(stranger) == {"orders": 0, "items": 0}

    # A member reads the RPC; a stranger sees nothing through it.
    async with as_user(session, o["user_id"]):
      assert len(await sales_order_invoiced_quantities(session, [str(o["order_id"])])) == 1
    async with as_user(session, stranger):
      assert await sales_order_invoiced_quantities(session, [str(o["order_id"])]) == []


class TestOverInvoicingGuard:
  async def test_sums_linked_lines_and_refuses_a_line_that_would_exceed_the_ordered_quantity(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 10)
    inv_a = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    await insert_invoice_item(session, inv_a, 6, o["item_id"])
    assert await invoiced_qty(session, o["order_id"], o["item_id"]) == 6

    inv_b = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    async with refused(session, "SALES_ORDER_OVER_INVOICED"):
      await insert_invoice_item(session, inv_b, 5, o["item_id"])
    await insert_invoice_item(session, inv_b, 4, o["item_id"])
    assert await invoiced_qty(session, o["order_id"], o["item_id"]) == 10

  async def test_releases_the_quantity_when_the_invoice_is_cancelled_or_credited(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 10)
    inv_a = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    await insert_invoice_item(session, inv_a, 10, o["item_id"])

    inv_b = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    async with refused(session, "SALES_ORDER_OVER_INVOICED"):
      await insert_invoice_item(session, inv_b, 1, o["item_id"])

    await session.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id"), {"id": inv_a})
    assert await invoiced_qty(session, o["order_id"], o["item_id"]) == 0
    await insert_invoice_item(session, inv_b, 10, o["item_id"])
    assert await invoiced_qty(session, o["order_id"], o["item_id"]) == 10

    # A credited invoice is by definition numbered (invoices_sent_requires_number).
    await session.execute(text("UPDATE invoices SET invoice_number = :n, status = 'credited' WHERE id = :id"), {"id": inv_b, "n": f"F-{str(inv_b)[:8]}"})
    assert await invoiced_qty(session, o["order_id"], o["item_id"]) == 0

  async def test_refuses_linking_an_invoice_line_to_another_companys_order_line(self, session: AsyncSession) -> None:
    victim = await seed_order_with_line(session, 10)
    attacker = await seed_company(session)
    await seed_settings(session, attacker.company_id, attacker.user_id)
    attacker_customer = await insert_customer(session, attacker.company_id, attacker.user_id)
    inv = await insert_invoice(session, attacker.company_id, attacker.user_id, attacker_customer)
    async with refused(session, "SALES_ORDER_ITEM_COMPANY_MISMATCH"):
      await insert_invoice_item(session, inv, 1, victim["item_id"])

  async def test_refuses_a_dangling_order_line_reference(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 1)
    inv = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"])
    async with refused(session):
      await insert_invoice_item(session, inv, 1, uuid4())


class TestOrderLineGuards:
  async def test_refuses_lowering_quantity_below_the_invoiced_quantity(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 10)
    inv = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    await insert_invoice_item(session, inv, 6, o["item_id"])

    async with refused(session, "SALES_ORDER_QUANTITY_BELOW_INVOICED"):
      await session.execute(text("UPDATE sales_order_items SET quantity = 5 WHERE id = :id"), {"id": o["item_id"]})
    await session.execute(text("UPDATE sales_order_items SET quantity = 6 WHERE id = :id"), {"id": o["item_id"]})
    await session.execute(text("UPDATE sales_order_items SET quantity = 12 WHERE id = :id"), {"id": o["item_id"]})

  async def test_refuses_delivered_qty_above_quantity(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 3)
    async with refused(session, "sales_order_items_delivered_within_ordered"):
      await session.execute(text("UPDATE sales_order_items SET delivered_qty = 4 WHERE id = :id"), {"id": o["item_id"]})
    await session.execute(text("UPDATE sales_order_items SET delivered_qty = 3 WHERE id = :id"), {"id": o["item_id"]})

  async def test_refuses_deleting_an_order_line_with_linked_invoice_lines(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 2)
    inv = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    await insert_invoice_item(session, inv, 1, o["item_id"])
    async with refused(session, "(?i)foreign key|violates"):
      await session.execute(text("DELETE FROM sales_order_items WHERE id = :id"), {"id": o["item_id"]})
    async with refused(session, "(?i)foreign key|violates"):
      await session.execute(text("DELETE FROM sales_orders WHERE id = :id"), {"id": o["order_id"]})


class TestCompletionMaintenance:
  async def test_flips_confirmed_to_completed_when_every_product_line_is_fully_invoiced_and_back_on_cancel(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 10)
    await insert_order_item(session, o["company_id"], o["order_id"], 0, line_type="text", sort_order=1)
    second = await insert_order_item(session, o["company_id"], o["order_id"], 2, sort_order=2)

    inv = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    await insert_invoice_item(session, inv, 10, o["item_id"])
    assert (await order_status(session, o["order_id"])).status == "confirmed"

    await insert_invoice_item(session, inv, 2, second)
    done = await order_status(session, o["order_id"])
    assert done.status == "completed"
    assert done.completed_at is not None

    await session.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id"), {"id": inv})
    reopened = await order_status(session, o["order_id"])
    assert reopened.status == "confirmed"
    assert reopened.completed_at is None

  async def test_reopens_when_a_draft_invoice_created_from_the_order_is_deleted(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 4)
    inv = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    await insert_invoice_item(session, inv, 4, o["item_id"])
    assert (await order_status(session, o["order_id"])).status == "completed"

    await session.execute(text("DELETE FROM invoice_items WHERE invoice_id = :id"), {"id": inv})
    await session.execute(text("DELETE FROM invoices WHERE id = :id"), {"id": inv})
    assert (await order_status(session, o["order_id"])).status == "confirmed"

  async def test_never_touches_draft_or_cancelled_orders(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_settings(session, s.company_id, s.user_id)
    customer_id = await insert_customer(session, s.company_id, s.user_id)
    draft = await insert_order(session, s.company_id, s.user_id, customer_id, "draft")
    draft_item = await insert_order_item(session, s.company_id, draft, 1)
    inv = await insert_invoice(session, s.company_id, s.user_id, customer_id, sales_order_id=draft)
    await insert_invoice_item(session, inv, 1, draft_item)
    assert (await order_status(session, draft)).status == "draft"

  async def test_completes_on_confirm_time_refresh_when_lines_are_already_covered_and_gates_the_rpc_on_membership(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_settings(session, s.company_id, s.user_id)
    customer_id = await insert_customer(session, s.company_id, s.user_id)
    draft = await insert_order(session, s.company_id, s.user_id, customer_id, "draft")
    item = await insert_order_item(session, s.company_id, draft, 1)
    inv = await insert_invoice(session, s.company_id, s.user_id, customer_id, sales_order_id=draft)
    await insert_invoice_item(session, inv, 1, item)
    await session.execute(text("UPDATE sales_orders SET status = 'confirmed' WHERE id = :id"), {"id": draft})
    assert (await order_status(session, draft)).status == "confirmed"

    outsider = await seed_company(session)
    async with as_user(session, outsider.user_id):
      async with refused(session, "(?i)unauthorized"):
        await refresh_completion(session, draft)

    async with as_user(session, s.user_id):
      await refresh_completion(session, draft)
      member_view = await scalar(session, "SELECT status FROM sales_orders WHERE id = :id", id=draft)
    assert member_view == "completed"


class TestSalesOrderInvoicedQuantities:
  async def test_returns_one_row_per_line_with_cancelled_and_credit_note_lines_excluded(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 10)
    second = await insert_order_item(session, o["company_id"], o["order_id"], 5, sort_order=1)
    inv_a = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"])
    await insert_invoice_item(session, inv_a, 3, o["item_id"])
    await insert_invoice_item(session, inv_a, 5, second)
    inv_cancelled = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], sales_order_id=o["order_id"], status="cancelled")
    await insert_invoice_item(session, inv_cancelled, 7, o["item_id"])
    credit_note = await insert_invoice(session, o["company_id"], o["user_id"], o["customer_id"], credited_invoice_id=inv_a)
    await insert_invoice_item(session, credit_note, -3, o["item_id"])

    rows = await sales_order_invoiced_quantities(session, [str(o["order_id"])])
    by_item = {r["sales_order_item_id"]: float(r["invoiced_qty"]) for r in rows}
    assert by_item == {o["item_id"]: 3, second: 5}


class TestSalesOrdersHardening:
  async def test_refuses_an_order_line_whose_company_differs_from_its_parent_order(self, session: AsyncSession) -> None:
    victim = await seed_order_with_line(session, 1)
    attacker = await seed_company(session)
    async with refused(session, "(?i)sales_order_items_order_company_fkey|foreign key"):
      await session.execute(
        text("INSERT INTO sales_order_items (company_id, sales_order_id, description, quantity) VALUES (:c, :o, 'Smuggled line', 1)"),
        {"c": attacker.company_id, "o": victim["order_id"]},
      )

  async def test_blocks_a_viewer_from_writing_orders_and_lets_a_member_through(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 1)
    viewer = await insert_user(session)
    await insert_company_member(session, o["company_id"], viewer, "viewer")
    member = await insert_user(session)
    await insert_company_member(session, o["company_id"], member, "member")
    insert = text("INSERT INTO sales_orders (company_id, user_id, customer_id) VALUES (:c, :u, :cu) RETURNING id")

    async with as_user(session, viewer, o["company_id"]):
      async with refused(session, "(?i)no write access|row-level security"):
        await session.execute(insert, {"c": o["company_id"], "u": viewer, "cu": o["customer_id"]})

    async with as_user(session, member, o["company_id"]):
      inserted = (await session.execute(insert, {"c": o["company_id"], "u": member, "cu": o["customer_id"]})).scalar_one()
    assert inserted

  async def test_carries_the_per_line_delivery_date_and_the_customer_vat_snapshot_columns(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 2)
    await session.execute(text("UPDATE sales_order_items SET delivered_qty = 1, last_delivery_date = '2026-09-01' WHERE id = :id"), {"id": o["item_id"]})
    await session.execute(
      text("UPDATE sales_orders SET customer_type_snapshot = 'eu_business', customer_vat_validated_snapshot = true WHERE id = :id"), {"id": o["order_id"]}
    )
    row = (
      await session.execute(
        text("""
          SELECT soi.last_delivery_date::text AS last_delivery_date, so.customer_type_snapshot
            FROM sales_order_items soi JOIN sales_orders so ON so.id = soi.sales_order_id
           WHERE soi.id = :id
        """),
        {"id": o["item_id"]},
      )
    ).one()
    assert row.last_delivery_date == "2026-09-01"
    assert row.customer_type_snapshot == "eu_business"
    async with refused(session, "(?i)check"):
      await session.execute(text("UPDATE sales_orders SET customer_type_snapshot = 'company' WHERE id = :id"), {"id": o["order_id"]})


class TestSalesOrderDimensionBags:
  async def test_refuses_a_non_object_bag_on_an_order_and_on_an_order_line_and_keeps_objects_writable(self, session: AsyncSession) -> None:
    o = await seed_order_with_line(session, 2)

    async with refused(session, "sales_orders_default_dimensions_is_object"):
      await session.execute(
        text("""INSERT INTO sales_orders (company_id, user_id, customer_id, default_dimensions) VALUES (:c, :u, :cu, '["6","P001"]'::jsonb)"""),
        {"c": o["company_id"], "u": o["user_id"], "cu": o["customer_id"]},
      )
    async with refused(session, "sales_orders_default_dimensions_is_object"):
      await session.execute(text("""UPDATE sales_orders SET default_dimensions = '"P001"'::jsonb WHERE id = :id"""), {"id": o["order_id"]})

    async with refused(session, "sales_order_items_dimensions_is_object"):
      await session.execute(
        text("""
          INSERT INTO sales_order_items (company_id, sales_order_id, description, quantity, dimensions)
          VALUES (:c, :o, 'Rad med trasig tagg', 1, '[]'::jsonb)
        """),
        {"c": o["company_id"], "o": o["order_id"]},
      )
    async with refused(session, "sales_order_items_dimensions_is_object"):
      await session.execute(text("UPDATE sales_order_items SET dimensions = '6'::jsonb WHERE id = :id"), {"id": o["item_id"]})

    await session.execute(text("""UPDATE sales_orders SET default_dimensions = '{"6":"P001"}'::jsonb WHERE id = :id"""), {"id": o["order_id"]})
    await session.execute(text("""UPDATE sales_order_items SET dimensions = '{"1":"KS01"}'::jsonb WHERE id = :id"""), {"id": o["item_id"]})
    row = (
      await session.execute(
        text("""
          SELECT so.default_dimensions, soi.dimensions
            FROM sales_orders so JOIN sales_order_items soi ON soi.sales_order_id = so.id
           WHERE soi.id = :id
        """),
        {"id": o["item_id"]},
      )
    ).one()
    assert (row.default_dimensions, row.dimensions) == ({"6": "P001"}, {"1": "KS01"})
