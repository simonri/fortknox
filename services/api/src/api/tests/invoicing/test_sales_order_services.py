"""The kundorder service tests (invoicing.api.14), on real Postgres:

- src/lib/sales-orders/__tests__/transitions.test.ts (11): transition_sales_order.
- src/lib/sales-orders/__tests__/register-delivery.test.ts (13): register_sales_order_delivery.
- src/lib/sales-orders/__tests__/write.test.ts (23): update_sales_order, create_sales_order, has_open_invoices.
- the createInvoiceFromSalesOrder block of create-invoice-from-order.test.ts (25), plus the consumer's 50-day hold on the derived due date.

The TS queued each Supabase answer over the fixtures.ts shapes; here the order, its lines and the customer are inserted
with the same defaults (test_sales_order_routes.py's row helpers). A queued invoiced quantity is a live invoice line
linked to the order line; a queued 0-row optimistic write or a trigger refusal is a competing write landing between the
service's read and its guarded write; a queued `{ error }` is a statement the database refuses. "Not called" becomes
"the rows are unchanged". The mocked invoice builder is a spy that records its input and either runs the real builder
or answers what the TS mock answered.
"""

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.common.dates import today_iso_stockholm
from api.invoices import build_invoice_write
from api.invoices.build_invoice_write import BuildResult
from api.models.user import User
from api.sales_orders import create_invoice, register_delivery, transitions, write
from api.sales_orders.create_invoice import create_invoice_from_sales_order
from api.sales_orders.register_delivery import register_sales_order_delivery
from api.sales_orders.transitions import transition_sales_order
from api.sales_orders.write import create_sales_order, has_open_invoices, update_sales_order
from api.tests.invoicing.conftest import insert_customer, insert_invoice, refuse, upsert_settings
from api.tests.invoicing.test_sales_order_routes import CUSTOMER, ITEM_1, ITEM_2, ORDER, confirmed, insert_item, insert_order, invoice_lines, order_customer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ITEM_3 = UUID("d1000000-0000-4000-8000-000000000003")
UNKNOWN_ITEM = "e1000000-0000-4000-8000-000000000009"
OTHER_CUSTOMER = UUID("c1000000-0000-4000-8000-000000000002")
BASE_LINE = {"description": "Konsulttimme", "quantity": 10, "unit": "h", "unit_price": 100, "vat_rate": 25}


async def row(session: AsyncSession, table: str, row_id: Any) -> dict[str, Any] | None:
  found = (await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id})).mappings().first()
  return dict(found) if found else None


async def items_of(session: AsyncSession, order_id: UUID = ORDER) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM sales_order_items WHERE sales_order_id = :o ORDER BY sort_order, id"), {"o": order_id})
  return [dict(r) for r in rows.mappings()]


def once_after(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, after: Callable[[], Awaitable[None]]) -> None:
  """Run `after` once, when the first call of `module.name` has returned: the competing write lands between the
  service's read and its guarded write."""
  real = getattr(module, name)
  fired = False

  async def wrapped(*args: Any, **kwargs: Any) -> Any:
    nonlocal fired
    result = await real(*args, **kwargs)
    if not fired:
      fired = True
      await after()
    return result

  monkeypatch.setattr(module, name, wrapped)


def record_statements(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> list[str]:
  seen: list[str] = []
  real = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    seen.append(str(statement))
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return seen


# ── transitions.test.ts ──────────────────────────────────────────────────────────────────────────────────────────


class TestTransitionSalesOrder:
  async def test_returns_not_found_when_the_order_does_not_exist(self, session: AsyncSession, company: UUID) -> None:
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="confirm")
    assert (result.ok, result.code) == (False, "SALES_ORDER_NOT_FOUND")

  async def test_refuses_a_transition_from_a_state_the_action_does_not_allow(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="confirm")
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_INVALID_STATE", {"status": "confirmed", "action": "confirm"})
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and order["confirmed_at"] == datetime(2026, 9, 1, 10, tzinfo=UTC)

  async def test_refuses_reopen_of_a_draft(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="reopen")
    assert (result.ok, result.code) == (False, "SALES_ORDER_INVALID_STATE")

  async def test_refuses_cancel_while_a_linked_invoice_carries_invoiced_quantity(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 2)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="cancel")
    assert (result.ok, result.code) == (False, "SALES_ORDER_HAS_INVOICES")
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and (order["status"], order["cancelled_at"]) == ("confirmed", None)

  async def test_refuses_cancel_while_a_header_linked_invoice_exists_even_with_zero_invoiced_quantity(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user)
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F-1", customer_id=CUSTOMER, sales_order_id=ORDER)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="cancel")
    assert (result.ok, result.code) == (False, "SALES_ORDER_HAS_INVOICES")

  async def test_refuses_confirm_when_the_order_has_no_customer(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user, customer_id=None)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="confirm")
    assert (result.ok, result.code) == (False, "SALES_ORDER_CUSTOMER_MISSING")

  async def test_confirms_a_draft_sets_confirmed_at_compare_and_sets_on_status_refreshes_completion(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    statements = record_statements(monkeypatch, session)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="confirm")
    assert result.ok and result.order is not None
    assert (result.order["status"], result.order["delivery_progress"], result.order["invoicing_progress"]) == ("confirmed", "none", "none")
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and order["status"] == "confirmed" and isinstance(order["confirmed_at"], datetime)
    update = next(s for s in statements if s.startswith("UPDATE sales_orders SET status"))
    # Compare-and-set on the status that was read.
    assert "AND status = :_s" in update
    assert any("refresh_sales_order_completion" in s for s in statements)

  async def test_reports_invalid_state_when_the_compare_and_set_matches_no_row_lost_race(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_order(session, company, user)

    async def competing_cancel() -> None:
      await session.execute(text("UPDATE sales_orders SET status = 'cancelled' WHERE id = :id"), {"id": ORDER})

    once_after(monkeypatch, transitions, "load_sales_order", competing_cancel)
    statements = record_statements(monkeypatch, session)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="confirm")
    assert (result.ok, result.code) == (False, "SALES_ORDER_INVALID_STATE")
    assert not any("refresh_sales_order_completion" in s for s in statements)
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and (order["status"], order["confirmed_at"]) == ("cancelled", None)

  async def test_cancels_a_draft_with_no_invoices_and_stamps_cancelled_at(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    statements = record_statements(monkeypatch, session)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="cancel")
    assert result.ok
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and order["status"] == "cancelled" and isinstance(order["cancelled_at"], datetime)
    assert not any("refresh_sales_order_completion" in s for s in statements)

  async def test_reopens_a_cancelled_order_back_to_draft_and_clears_every_timestamp(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user, status="cancelled", confirmed_at="2026-09-01T10:00:00Z")
    await session.execute(text("UPDATE sales_orders SET cancelled_at = TIMESTAMPTZ '2026-09-02 10:00:00+00' WHERE id = :id"), {"id": ORDER})
    await insert_item(session, company)
    result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="reopen")
    assert result.ok
    order = await row(session, "sales_orders", ORDER)
    assert order is not None
    assert (order["status"], order["cancelled_at"], order["confirmed_at"], order["completed_at"]) == ("draft", None, None, None)

  async def test_surfaces_a_db_error_from_the_update_as_a_db_error_failure(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user)
    async with refuse(session, "sales_orders", "UPDATE"):
      result = await transition_sales_order(session, company_id=company, order_id=str(ORDER), action="confirm")
    assert result.ok is False and result.db_error is not None
    assert "connection reset" in str(result.db_error)


# ── register-delivery.test.ts ────────────────────────────────────────────────────────────────────────────────────


async def deliver(session: AsyncSession, company: UUID, lines: list[tuple[Any, float]], delivery_date: str | None = None) -> Any:
  input_: dict[str, Any] = {"lines": [{"sales_order_item_id": str(i), "delivered_qty": q} for i, q in lines]}
  if delivery_date is not None:
    input_["delivery_date"] = delivery_date
  return await register_sales_order_delivery(session, company_id=company, order_id=str(ORDER), input_=input_)


async def item_state(session: AsyncSession, item_id: UUID) -> tuple[Any, Any]:
  found = await row(session, "sales_order_items", item_id)
  assert found is not None
  return found["delivered_qty"], found["last_delivery_date"]


async def header_delivery_date(session: AsyncSession) -> Any:
  order = await row(session, "sales_orders", ORDER)
  assert order is not None
  return order["last_delivery_date"]


class TestRegisterSalesOrderDelivery:
  async def test_returns_not_found_for_a_missing_order(self, session: AsyncSession, company: UUID) -> None:
    result = await deliver(session, company, [(ITEM_1, 1)])
    assert (result.ok, result.code) == (False, "SALES_ORDER_NOT_FOUND")

  async def test_refuses_delivery_on_an_order_that_is_not_confirmed(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    result = await deliver(session, company, [(ITEM_1, 1)])
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_INVALID_STATE", {"status": "draft", "action": "deliver"})
    assert await item_state(session, ITEM_1) == (0, None)

  async def test_refuses_delivery_on_a_cancelled_order(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user, status="cancelled")
    await insert_item(session, company)
    result = await deliver(session, company, [(ITEM_1, 1)])
    assert (result.ok, result.code) == (False, "SALES_ORDER_INVALID_STATE")

  async def test_refuses_delivering_more_than_the_ordered_quantity_before_touching_any_line(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user)
    await insert_item(session, company, id=ITEM_2, sort_order=1, quantity=5, line_total=500)
    result = await deliver(session, company, [(ITEM_1, 10), (ITEM_2, 6)])
    assert (result.ok, result.code) == (False, "SALES_ORDER_OVER_DELIVERED")
    assert result.details == {"sales_order_item_id": str(ITEM_2), "quantity": 5, "delivered_qty": 6}
    # Validation runs over every line first: the valid first line is not written either.
    assert await item_state(session, ITEM_1) == (0, None)

  async def test_refuses_a_line_id_that_is_not_on_the_order(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user)
    result = await deliver(session, company, [(UNKNOWN_ITEM, 1)])
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_LINE_NOT_FOUND", {"sales_order_item_id": UNKNOWN_ITEM})

  async def test_writes_the_cumulative_quantity_and_moves_last_delivery_date_when_a_quantity_increased(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user, delivered=2)
    result = await deliver(session, company, [(ITEM_1, 6)], "2026-09-02")
    assert result.ok and result.order is not None
    assert result.order["delivery_progress"] == "partial"
    # The line that increased records the delivery date as its own last_delivery_date.
    assert await item_state(session, ITEM_1) == (6, date(2026, 9, 2))
    assert await header_delivery_date(session) == date(2026, 9, 2)

  async def test_defaults_the_delivery_date_to_today_in_europe_stockholm_when_none_is_given(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # 22:30 UTC on 30 June is already 1 July in Stockholm (CEST, UTC+2).
    monkeypatch.setattr(register_delivery, "today_iso_stockholm", lambda: today_iso_stockholm(datetime(2026, 6, 30, 22, 30, tzinfo=UTC)))
    await confirmed(session, company, user)
    result = await deliver(session, company, [(ITEM_1, 3)])
    assert result.ok
    assert await header_delivery_date(session) == date(2026, 7, 1)
    assert await item_state(session, ITEM_1) == (3, date(2026, 7, 1))

  async def test_returns_invalid_state_when_a_line_update_matches_zero_rows_concurrent_registration(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)

    async def competing_delivery() -> None:
      await session.execute(text("UPDATE sales_order_items SET delivered_qty = 3 WHERE id = :id"), {"id": ITEM_1})

    once_after(monkeypatch, register_delivery, "load_sales_order", competing_delivery)
    result = await deliver(session, company, [(ITEM_1, 6)], "2026-09-02")
    assert (result.ok, result.code) == (False, "SALES_ORDER_INVALID_STATE")
    assert result.details == {"action": "deliver", "sales_order_item_id": str(ITEM_1), "reason": "delivered quantity changed concurrently"}
    # The optimistic predicate kept the competing value, and the header is never stamped.
    assert await item_state(session, ITEM_1) == (3, None)
    assert await header_delivery_date(session) is None

  async def test_treats_a_line_gone_since_the_read_as_the_same_concurrency_conflict(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The TS's `{ data: null }` update result: the line no longer matches at all."""
    await confirmed(session, company, user)

    async def competing_delete() -> None:
      await session.execute(text("DELETE FROM sales_order_items WHERE id = :id"), {"id": ITEM_1})

    once_after(monkeypatch, register_delivery, "load_sales_order", competing_delete)
    result = await deliver(session, company, [(ITEM_1, 1)])
    assert (result.ok, result.code) == (False, "SALES_ORDER_INVALID_STATE")
    assert await header_delivery_date(session) is None

  async def test_does_not_move_last_delivery_date_when_no_quantity_increased_idempotent_retry(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user, delivered=6)
    statements = record_statements(monkeypatch, session)
    result = await deliver(session, company, [(ITEM_1, 6)], "2026-09-05")
    assert result.ok
    # The line is still written (cumulative value), but its last_delivery_date is left untouched.
    line_updates = [s for s in statements if "UPDATE sales_order_items" in s]
    assert len(line_updates) == 1 and "last_delivery_date" not in line_updates[0]
    assert await item_state(session, ITEM_1) == (6, None)
    assert await header_delivery_date(session) is None

  async def test_stamps_last_delivery_date_only_on_the_lines_that_increased_in_a_mixed_delivery(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user, delivered=4, last_delivery_date=date(2026, 8, 20))
    await insert_item(session, company, id=ITEM_2, sort_order=1, quantity=5, delivered_qty=1, line_total=500)
    result = await deliver(session, company, [(ITEM_1, 4), (ITEM_2, 3)], "2026-09-03")
    assert result.ok
    assert await item_state(session, ITEM_1) == (4, date(2026, 8, 20))
    assert await item_state(session, ITEM_2) == (3, date(2026, 9, 3))
    assert await header_delivery_date(session) == date(2026, 9, 3)

  async def test_skips_text_rows_without_writing_them(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_order(session, company, user, status="confirmed", confirmed_at="2026-09-01T10:00:00Z")
    await insert_item(session, company, line_type="text", quantity=0, unit="", unit_price=0, vat_rate=0, line_total=0)
    await insert_item(session, company, id=ITEM_2, sort_order=1, quantity=4, line_total=400)
    statements = record_statements(monkeypatch, session)
    result = await deliver(session, company, [(ITEM_1, 99), (ITEM_2, 4)])
    assert result.ok
    assert len([s for s in statements if "UPDATE sales_order_items" in s]) == 1
    assert await item_state(session, ITEM_1) == (0, None)
    assert (await item_state(session, ITEM_2))[0] == 4

  async def test_maps_the_delivered_within_ordered_db_constraint_onto_over_delivered(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)

    async def competing_reduction() -> None:
      await session.execute(text("UPDATE sales_order_items SET quantity = 3, line_total = 300 WHERE id = :id"), {"id": ITEM_1})

    once_after(monkeypatch, register_delivery, "load_sales_order", competing_reduction)
    result = await deliver(session, company, [(ITEM_1, 5)])
    assert (result.ok, result.code) == (False, "SALES_ORDER_OVER_DELIVERED")


# ── write.test.ts ────────────────────────────────────────────────────────────────────────────────────────────────


async def update(session: AsyncSession, company: UUID, **input_: Any) -> Any:
  return await update_sales_order(session, company_id=company, order_id=str(ORDER), input_=input_)


class TestUpdateSalesOrder:
  async def test_returns_not_found_for_a_missing_order(self, session: AsyncSession, company: UUID) -> None:
    result = await update(session, company, notes="x")
    assert (result.ok, result.code) == (False, "SALES_ORDER_NOT_FOUND")

  async def test_refuses_edits_on_a_completed_order(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user)
    # The completion trigger moves the order to completed once the line is fully invoiced.
    await invoice_lines(session, company, user, ITEM_1, 10)
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and order["status"] == "completed"
    result = await update(session, company, notes="Sen")
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_NOT_EDITABLE", {"status": "completed"})
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and order["notes"] is None

  async def test_refuses_edits_on_a_cancelled_order(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user, status="cancelled")
    result = await update(session, company, notes="Sen")
    assert (result.ok, result.code) == (False, "SALES_ORDER_NOT_EDITABLE")

  async def test_refuses_dropping_a_line_that_has_invoiced_quantity(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user)
    await insert_item(session, company, id=ITEM_2, sort_order=1, description="Licens", quantity=2, line_total=200)
    await invoice_lines(session, company, user, ITEM_1, 3)
    # Only item2 comes back: item1 (3 invoiced) would be deleted.
    result = await update(session, company, items=[{"id": str(ITEM_2), **BASE_LINE, "description": "Licens", "quantity": 2}])
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_LINE_LOCKED", {"sales_order_item_id": str(ITEM_1)})
    assert len(await items_of(session)) == 2
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and order["customer_type_snapshot"] is None

  async def test_refuses_dropping_a_line_that_has_delivered_quantity(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user, delivered=1)
    await insert_item(session, company, id=ITEM_2, sort_order=1, quantity=2, line_total=200)
    result = await update(session, company, items=[{"id": str(ITEM_2), **BASE_LINE, "quantity": 2}])
    assert (result.ok, result.code) == (False, "SALES_ORDER_LINE_LOCKED")

  async def test_refuses_lowering_a_line_below_its_delivered_quantity(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user, delivered=5)
    result = await update(session, company, items=[{"id": str(ITEM_1), **BASE_LINE, "quantity": 3}])
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_OVER_DELIVERED", {"sales_order_item_id": str(ITEM_1), "delivered_qty": 5})
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and order["customer_type_snapshot"] is None

  async def test_refuses_lowering_a_line_below_its_invoiced_quantity(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 4)
    result = await update(session, company, items=[{"id": str(ITEM_1), **BASE_LINE, "quantity": 3}])
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_QUANTITY_BELOW_INVOICED", {"sales_order_item_id": str(ITEM_1), "invoiced_qty": 4})

  async def test_refuses_a_line_id_that_does_not_belong_to_the_order(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    result = await update(session, company, items=[{"id": UNKNOWN_ITEM, **BASE_LINE}])
    assert (result.ok, result.code) == (False, "SALES_ORDER_LINE_NOT_FOUND")

  async def test_returns_customer_not_found_when_the_new_customer_is_not_in_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    result = await update(session, company, customer_id=str(OTHER_CUSTOMER))
    assert (result.ok, result.code) == (False, "CUSTOMER_NOT_FOUND")

  async def test_revalidates_stored_lines_when_only_the_customer_changes(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company, vat_rate=25)
    await insert_customer(
      session, company, user.id, "Testbrand AB", id=OTHER_CUSTOMER, customer_type="eu_business", vat_number="DE123456789", vat_number_validated=True
    )
    before = await items_of(session)
    result = await update(session, company, customer_id=str(OTHER_CUSTOMER))
    # 25 % is permitted for a validated EU business (taxed where performed), so the customer change goes through and
    # only the header is written, with the snapshot refreshed to the NEW customer's VAT facts.
    assert result.ok
    order = await row(session, "sales_orders", ORDER)
    assert order is not None
    assert (order["customer_id"], order["customer_type_snapshot"], order["customer_vat_validated_snapshot"]) == (OTHER_CUSTOMER, "eu_business", True)
    assert await items_of(session) == before

  async def test_refuses_a_customer_change_with_has_invoices_once_a_line_has_invoiced_quantity(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 2)
    statements = record_statements(monkeypatch, session)
    result = await update(session, company, customer_id=str(OTHER_CUSTOMER), notes="Byt kund")
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_HAS_INVOICES", {"field": "customer_id"})
    # The check runs before the customer is even loaded and nothing is written.
    assert not any("FROM customers WHERE id" in s and "SELECT *" in s for s in statements)
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and (order["customer_id"], order["notes"]) == (CUSTOMER, None)

  async def test_refuses_a_currency_change_when_a_header_linked_invoice_exists_even_with_zero_invoiced_quantity(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user)
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F-1", customer_id=CUSTOMER, sales_order_id=ORDER)
    result = await update(session, company, currency="EUR")
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_HAS_INVOICES", {"field": "currency"})
    order = await row(session, "sales_orders", ORDER)
    assert order is not None and order["currency"] == "SEK"

  async def test_skips_the_open_invoice_check_when_customer_id_and_currency_are_unchanged(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 2)
    checks: list[Any] = []

    async def no_check(*args: Any) -> Any:
      checks.append(args)
      return True, None

    monkeypatch.setattr(write, "has_open_invoices", no_check)
    result = await update(session, company, customer_id=str(CUSTOMER), currency="SEK", notes="Samma kund")
    assert result.ok and result.order is not None and result.order["notes"] == "Samma kund"
    assert checks == []

  async def test_updates_header_only_when_no_lines_are_given_keeping_stored_totals(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user, your_reference="Anna", our_reference="Bo", invoice_marking="PO-1", default_dimensions='{"1": "KS01"}')
    await insert_item(session, company)
    before = await items_of(session)
    result = await update(session, company, notes="Leverans till lagret", requested_delivery_date="2026-09-15")
    assert result.ok and result.order is not None and result.order["notes"] == "Leverans till lagret"
    order = await row(session, "sales_orders", ORDER)
    assert order is not None
    assert (order["subtotal"], order["vat_amount"], order["total"]) == (1000, 250, 1250)
    assert (order["notes"], order["requested_delivery_date"]) == ("Leverans till lagret", date(2026, 9, 15))
    assert (order["customer_type_snapshot"], order["customer_vat_validated_snapshot"]) == ("swedish_business", False)
    # Omitted inputs leave their columns alone.
    assert (order["customer_id"], order["currency"], order["order_date"], order["your_reference"], order["our_reference"], order["default_dimensions"]) == (
      CUSTOMER,
      "SEK",
      date(2026, 9, 1),
      "Anna",
      "Bo",
      {"1": "KS01"},
    )
    assert order["invoice_marking"] == "PO-1"
    assert await items_of(session) == before

  async def test_writes_the_orders_marking_and_null_clears_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_order(session, company, user, status="confirmed", invoice_marking="PO-1000")
    await insert_item(session, company)
    for marking in ("PO-4711", None):
      result = await update(session, company, invoice_marking=marking)
      assert result.ok
      assert (await row(session, "sales_orders", ORDER) or {})["invoice_marking"] == marking

  async def test_replaces_lines_updates_kept_lines_by_id_inserts_new_ones_deletes_omitted_ones_recomputes_totals(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user, delivered=2)
    await insert_item(session, company, id=ITEM_2, sort_order=1, description="Bortplockad", quantity=1, line_total=100)
    result = await update(
      session,
      company,
      items=[{"id": str(ITEM_1), **BASE_LINE, "quantity": 12}, {"description": "Resa", "quantity": 1, "unit": "st", "unit_price": 500, "vat_rate": 6}],
    )
    assert result.ok
    # 12 x 100 @ 25 % + 500 @ 6 %
    order = await row(session, "sales_orders", ORDER)
    assert order is not None
    assert (order["subtotal"], order["vat_amount"], order["total"]) == (1700, 330, 2030)
    assert (order["customer_type_snapshot"], order["customer_vat_validated_snapshot"], order["customer_id"], order["notes"]) == (
      "swedish_business",
      False,
      CUSTOMER,
      None,
    )
    lines = await items_of(session)
    assert [line["id"] for line in lines if line["id"] in (ITEM_1, ITEM_2)] == [ITEM_1]
    kept = lines[0]
    assert (kept["id"], kept["quantity"], kept["sort_order"], kept["line_total"], kept["delivered_qty"]) == (ITEM_1, 12, 0, 1200, 2)
    added = lines[1]
    assert added["id"] not in (ITEM_1, ITEM_2)
    assert (added["description"], added["sort_order"], added["vat_rate"], added["line_total"], added["company_id"], added["sales_order_id"]) == (
      "Resa",
      1,
      6,
      500,
      company,
      ORDER,
    )

  async def test_maps_the_quantity_below_invoiced_trigger_onto_quantity_below_invoiced_race(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)

    async def competing_invoice() -> None:
      await invoice_lines(session, company, user, ITEM_1, 4)

    # The pre-check sees nothing invoiced; an invoice line lands before the line update.
    once_after(monkeypatch, write, "load_sales_order", competing_invoice)
    result = await update(session, company, items=[{"id": str(ITEM_1), **BASE_LINE, "quantity": 3}])
    assert (result.ok, result.code) == (False, "SALES_ORDER_QUANTITY_BELOW_INVOICED")


async def order_count(session: AsyncSession, company: UUID) -> int:
  return int(await session.scalar(text("SELECT count(*) FROM sales_orders WHERE company_id = :c"), {"c": company}) or 0)


class TestCreateSalesOrder:
  async def test_returns_customer_not_found_when_the_customer_is_not_in_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await create_sales_order(session, company_id=company, user_id=user.id, input_={"customer_id": str(CUSTOMER), "items": [BASE_LINE]})
    assert (result.ok, result.code, result.details) == (False, "CUSTOMER_NOT_FOUND", {"customerId": str(CUSTOMER)})
    assert await order_count(session, company) == 0

  async def test_propagates_the_vat_gate_before_any_insert(self, session: AsyncSession, company: UUID, user: User) -> None:
    await order_customer(session, company, user, customer_type="non_eu_business")
    result = await create_sales_order(
      session, company_id=company, user_id=user.id, input_={"customer_id": str(CUSTOMER), "items": [{**BASE_LINE, "vat_rate": 20}]}
    )
    assert (result.ok, result.code) == (False, "INVOICE_CREATE_VAT_RULE_VIOLATION")
    assert await order_count(session, company) == 0

  async def test_inserts_header_and_lines_numbers_the_order_and_reloads_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    await order_customer(session, company, user)
    await upsert_settings(session, company, user.id, next_sales_order_number=1)
    result = await create_sales_order(
      session,
      company_id=company,
      user_id=user.id,
      input_={
        "customer_id": str(CUSTOMER),
        "order_date": "2026-09-01",
        "items": [BASE_LINE, {"line_type": "text", "description": "Tack för din order", "quantity": 0, "unit": "", "unit_price": 0}],
      },
    )
    assert result.ok and result.order is not None
    assert result.order["order_number"] == "OR-1"
    order = await row(session, "sales_orders", result.order["id"])
    assert order is not None
    assert {k: order[k] for k in ("company_id", "user_id", "customer_id", "status", "source_invoice_id", "order_date", "currency")} == {
      "company_id": company,
      "user_id": user.id,
      "customer_id": CUSTOMER,
      "status": "draft",
      "source_invoice_id": None,
      "order_date": date(2026, 9, 1),
      "currency": "SEK",
    }
    assert (order["subtotal"], order["vat_amount"], order["total"]) == (1000, 250, 1250)
    # No Märkning stated: the order has none, and its invoices take the card's.
    assert order["invoice_marking"] is None
    # The customer facts the lines were VAT-validated under travel with the order.
    assert (order["customer_type_snapshot"], order["customer_vat_validated_snapshot"]) == ("swedish_business", False)
    lines = await items_of(session, order["id"])
    assert len(lines) == 2
    assert (lines[0]["sales_order_id"], lines[0]["company_id"], lines[0]["line_type"]) == (order["id"], company, "product")
    assert (lines[1]["line_type"], lines[1]["quantity"], lines[1]["line_total"]) == ("text", 0, 0)

  async def test_stores_the_marking_stated_for_the_order(self, session: AsyncSession, company: UUID, user: User) -> None:
    await order_customer(session, company, user)
    result = await create_sales_order(
      session, company_id=company, user_id=user.id, input_={"customer_id": str(CUSTOMER), "invoice_marking": "PO-4711", "items": [BASE_LINE]}
    )
    assert result.ok and result.order is not None
    assert (await row(session, "sales_orders", result.order["id"]) or {})["invoice_marking"] == "PO-4711"

  async def test_rolls_the_header_back_when_the_line_insert_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    await order_customer(session, company, user)
    await upsert_settings(session, company, user.id, next_sales_order_number=1)
    async with refuse(session, "sales_order_items", "INSERT", "insert failed"):
      result = await create_sales_order(session, company_id=company, user_id=user.id, input_={"customer_id": str(CUSTOMER), "items": [BASE_LINE]})
    assert result.ok is False and result.db_error is not None
    assert await order_count(session, company) == 0
    # Numbering never ran: the counter is untouched.
    assert await session.scalar(text("SELECT next_sales_order_number FROM company_settings WHERE company_id = :c"), {"c": company}) == 1

  async def test_still_returns_the_order_when_numbering_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    """No company_settings row: the numbering RPC raises and the order is numbered on the next write."""
    await order_customer(session, company, user)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    result = await create_sales_order(session, company_id=company, user_id=user.id, input_={"customer_id": str(CUSTOMER), "items": [BASE_LINE]})
    assert result.ok and result.order is not None
    assert result.order["order_number"] is None


class TestHasOpenInvoices:
  async def test_is_open_as_soon_as_any_line_carries_invoiced_quantity(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)
    await invoice_lines(session, company, user, ITEM_1, 1)
    statements = record_statements(monkeypatch, session)
    assert await has_open_invoices(session, company, str(ORDER)) == (True, None)
    # No header count needed.
    assert not any("FROM invoices WHERE company_id" in s for s in statements)

  async def test_falls_back_to_a_header_count_when_no_line_is_invoiced(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)
    statements = record_statements(monkeypatch, session)
    assert await has_open_invoices(session, company, str(ORDER)) == (False, None)
    assert any("sales_order_id = CAST(:o AS uuid)" in s for s in statements)


# ── create-invoice-from-order.test.ts: createInvoiceFromSalesOrder ──────────────────────────────────────────────


def ok_build(**invoice_fields: Any) -> BuildResult:
  """The TS's okBuild: 8 h of item1 at 100, 25 %."""
  return BuildResult(
    ok=True,
    invoice_fields={
      "customer_id": str(CUSTOMER),
      "invoice_date": "2026-09-02",
      "due_date": "2026-10-02",
      "currency": "SEK",
      "subtotal": 800,
      "vat_amount": 200,
      "total": 1000,
      "vat_treatment": "standard_25",
      **invoice_fields,
    },
    items=[
      {
        "sort_order": 0,
        "line_type": "product",
        "description": "Konsulttimme",
        "quantity": 8,
        "unit": "h",
        "unit_price": 100,
        "line_total": 800,
        "vat_rate": 25,
        "vat_amount": 200,
        "sales_order_item_id": str(ITEM_1),
        # PostgREST left an absent key to the column default; this insert binds every column.
        "discount_percent": 0,
        "deduction_amount": 0,
        "dimensions": {},
      }
    ],
  )


class BuildSpy:
  """mockBuildInvoiceWriteData: records each call's input, and answers `answer` (the TS's mockResolvedValue) or, when
  it is None, runs the real builder."""

  def __init__(self, answer: BuildResult | None) -> None:
    self.answer = answer
    self.calls: list[dict[str, Any]] = []
    self.real = build_invoice_write.build_invoice_write_data

  async def __call__(self, session: AsyncSession, **kwargs: Any) -> BuildResult:
    self.calls.append(kwargs)
    if self.answer is None:
      return await self.real(session, **kwargs)
    return self.answer

  @property
  def input(self) -> dict[str, Any]:
    return self.calls[0]["input_"]


@pytest.fixture
def builder(monkeypatch: pytest.MonkeyPatch) -> BuildSpy:
  spy = BuildSpy(ok_build())
  monkeypatch.setattr(build_invoice_write, "build_invoice_write_data", spy)
  return spy


async def invoice_from_order(session: AsyncSession, company: UUID, user: User, **input_: Any) -> Any:
  return await create_invoice_from_sales_order(session, company_id=company, user_id=user.id, order_id=str(ORDER), input_=input_)


async def confirmed_order(session: AsyncSession, company: UUID, user: User, **order: Any) -> None:
  await insert_order(session, company, user, status="confirmed", **order)
  await insert_item(session, company)


async def order_invoices(session: AsyncSession) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM invoices WHERE sales_order_id = :o"), {"o": ORDER})
  return [dict(r) for r in rows.mappings()]


@pytest.mark.usefixtures("builder")
class TestCreateInvoiceFromSalesOrder:
  async def test_returns_not_found_for_a_missing_order(self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy) -> None:
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code) == (False, "SALES_ORDER_NOT_FOUND")
    assert builder.calls == []

  async def test_refuses_invoicing_an_order_that_is_not_confirmed(self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy) -> None:
    await insert_order(session, company, user)
    await insert_item(session, company)
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_INVALID_STATE", {"status": "draft", "action": "invoice"})
    assert builder.calls == []

  async def test_refuses_when_nothing_remains_to_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    await confirmed(session, company, user, quantity=4, line_total=400)
    await invoice_lines(session, company, user, ITEM_1, 4)
    # The completion trigger moved the order to completed; the TS's fixture kept it confirmed.
    await session.execute(text("UPDATE sales_orders SET status = 'confirmed' WHERE id = :id"), {"id": ORDER})
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code) == (False, "SALES_ORDER_NOTHING_TO_INVOICE")
    assert await order_invoices(session) == []

  async def test_fails_closed_with_fx_rate_unavailable_when_a_foreign_currency_order_gets_no_riksbanken_rate(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    await insert_order(session, company, user, status="confirmed", currency="EUR")
    await insert_item(session, company)
    # The builder leaves exchange_rate NULL on a miss; booking that 1:1 as kronor is what convertToInvoice refuses.
    builder.answer = ok_build(currency="EUR", exchange_rate=None, exchange_rate_date=None, total_sek=None)
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code, result.details) == (False, "SALES_ORDER_INVOICE_FX_RATE_UNAVAILABLE", {"currency": "EUR"})
    assert await order_invoices(session) == []

  # crm#1200: the order's Er referens, else the customer card's Fakturareferens.
  @pytest.mark.parametrize(
    ("order_reference", "built"),
    [
      pytest.param(None, "KST 4410", id="the customer card's Fakturareferens when the order has no Er referens"),
      pytest.param("Anna Andersson", "Anna Andersson", id="the order's own Er referens over the customer card"),
    ],
  )
  async def test_builds_the_invoice_with_er_referens(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy, order_reference: str | None, built: str
  ) -> None:
    await order_customer(session, company, user, invoice_reference="KST 4410", contact_person="Karin Ek")
    await confirmed_order(session, company, user, your_reference=order_reference)
    assert (await invoice_from_order(session, company, user)).ok
    assert builder.input["your_reference"] == built

  # The order's Märkning (copied from its offert or proforma, or typed on the order), else the customer card's.
  @pytest.mark.parametrize(
    ("order_marking", "card_marking", "built"),
    [
      pytest.param("PO-4711", "4500012345", "PO-4711", id="the order's own over the customer card's"),
      pytest.param(None, "4500012345", "4500012345", id="the customer card's when the order has none"),
      pytest.param("   ", "4500012345", "4500012345", id="a blank one on the order is none"),
      pytest.param(None, None, None, id="left out when neither has one"),
    ],
  )
  async def test_builds_the_invoice_with_markning(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy, order_marking: str | None, card_marking: str | None, built: str | None
  ) -> None:
    await order_customer(session, company, user, invoice_marking=card_marking)
    await confirmed_order(session, company, user, invoice_marking=order_marking)
    assert (await invoice_from_order(session, company, user)).ok
    assert builder.input.get("invoice_marking") == built
    assert ("invoice_marking" in builder.input) == (built is not None)

  # The due date of a draft the caller leaves it off: calendar days from the invoice date, whatever the process zone,
  # on the customer's terms.
  async def test_due_date_counts_calendar_days_across_the_spring_clock_change_in_a_swedish_process(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await order_customer(session, company, user, default_payment_terms=30)
    await confirmed_order(session, company, user)
    monkeypatch.setenv("TZ", "Europe/Stockholm")
    time.tzset()
    try:
      assert (await invoice_from_order(session, company, user, invoice_date="2026-02-28")).ok
    finally:
      monkeypatch.undo()
      time.tzset()
    assert builder.input["due_date"] == "2026-03-30"

  async def test_due_date_of_a_customer_without_terms_takes_the_company_default(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    await upsert_settings(session, company, user.id, invoice_default_days=10)
    await order_customer(session, company, user, default_payment_terms=None)
    await confirmed_order(session, company, user)
    assert (await invoice_from_order(session, company, user, invoice_date="2026-09-02")).ok
    assert builder.input["due_date"] == "2026-09-12"

  async def test_due_date_of_a_consumer_is_held_at_50_days(self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy) -> None:
    await order_customer(session, company, user, customer_type="individual", default_payment_terms=60)
    await confirmed_order(session, company, user)
    assert (await invoice_from_order(session, company, user, invoice_date="2026-12-01")).ok
    assert builder.input["due_date"] == "2027-01-20"

  async def test_still_creates_the_invoice_for_a_foreign_currency_order_when_the_rate_is_present(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    await insert_order(session, company, user, status="confirmed", currency="EUR")
    await insert_item(session, company)
    builder.answer = ok_build(currency="EUR", exchange_rate=11.45, exchange_rate_date="2026-09-02")
    result = await invoice_from_order(session, company, user)
    assert result.ok
    [invoice] = await order_invoices(session)
    assert (invoice["currency"], invoice["exchange_rate"]) == ("EUR", Decimal("11.45"))

  async def test_returns_customer_not_found_when_the_raw_customer_row_is_gone(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)

    async def customer_deleted() -> None:
      await session.execute(text("DELETE FROM customers WHERE id = :id"), {"id": CUSTOMER})

    # Gone after the order was read: the order still names it, the raw customer read finds nothing.
    once_after(monkeypatch, create_invoice, "load_sales_order", customer_deleted)
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code, result.details) == (False, "CUSTOMER_NOT_FOUND", {"customerId": str(CUSTOMER)})

  async def test_creates_an_unnumbered_draft_linked_to_the_order_each_line_carrying_its_sales_order_item_id(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    builder.answer = None
    await upsert_settings(session, company, user.id, vat_registered=True)
    await order_customer(session, company, user, default_payment_terms=20)
    await insert_order(session, company, user, status="confirmed", order_number="OR-7", your_reference="Anna", last_delivery_date=date(2026, 8, 30))
    await insert_item(session, company, discount_percent=10, line_total=900)
    await insert_item(session, company, id=ITEM_3, sort_order=1, line_type="text", description="Tack", quantity=0, unit="", unit_price=0, line_total=0)
    await invoice_lines(session, company, user, ITEM_1, 2)

    result = await invoice_from_order(session, company, user, invoice_date="2026-09-02")

    assert result.ok and result.order is not None
    assert result.order["invoicing_progress"] == "full"
    # Builder input: the remaining 8 of item1, the text row carried along, sales_order_item_id on the product line, due
    # date from customer terms, no delivery date because nothing was delivered.
    assert builder.calls[0]["document_type"] == "invoice"
    built = builder.input
    assert (built["due_date"], built["delivery_date"], built["notes"], built["your_reference"]) == ("2026-09-22", None, "Kundorder OR-7", "Anna")
    product, text_row = built["items"]
    assert {k: product[k] for k in ("line_type", "quantity", "unit_price", "discount_percent", "vat_rate", "sales_order_item_id")} == {
      "line_type": "product",
      "quantity": 8,
      "unit_price": 100,
      "discount_percent": 10,
      "vat_rate": 25,
      "sales_order_item_id": str(ITEM_1),
    }
    assert (text_row["line_type"], text_row["description"], text_row["quantity"]) == ("text", "Tack", 0)

    [invoice] = await order_invoices(session)
    assert invoice["id"] == UUID(str(result.extra["invoice"]["id"]))
    assert (invoice["user_id"], invoice["company_id"], invoice["invoice_number"], invoice["status"]) == (user.id, company, None, "draft")
    # The real builder: 8 x 100 less 10 % at 25 %.
    assert (invoice["subtotal"], invoice["total"]) == (720, 900)
    rows = await session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :i ORDER BY sort_order"), {"i": invoice["id"]})
    items = [dict(r) for r in rows.mappings()]
    assert [(i["line_type"], i["sales_order_item_id"]) for i in items] == [("product", ITEM_1), ("text", None)]

  async def test_hands_the_order_default_dimensions_and_each_line_bag_to_the_invoice_builder(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    await insert_order(session, company, user, status="confirmed", default_dimensions='{"1": "KS01"}')
    await insert_item(session, company, dimensions='{"6": "P001"}')
    result = await invoice_from_order(session, company, user)
    assert result.ok
    assert builder.input["default_dimensions"] == {"1": "KS01"}
    assert builder.input["items"][0]["dimensions"] == {"6": "P001"}

  async def test_sets_delivery_date_from_the_picked_lines_when_the_pick_is_covered_by_deliveries(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    # The header last_delivery_date is display-only and deliberately later than the line's date: the invoice must take
    # the LINE date.
    await insert_order(session, company, user, status="confirmed", last_delivery_date=date(2026, 9, 1))
    await insert_item(session, company, delivered_qty=4, last_delivery_date=date(2026, 8, 30))
    result = await invoice_from_order(session, company, user, mode="delivered", due_date="2026-09-30")
    assert result.ok
    assert (builder.input["delivery_date"], builder.input["due_date"], builder.input["items"][0]["quantity"]) == ("2026-08-30", "2026-09-30", 4)

  async def test_leaves_delivery_date_null_when_the_pick_reaches_undelivered_quantity_advance_invoice(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    await insert_order(session, company, user, status="confirmed", last_delivery_date=date(2026, 8, 30))
    await insert_item(session, company, delivered_qty=4, last_delivery_date=date(2026, 8, 30))
    # mode remaining: all 10, of which only 4 were delivered.
    result = await invoice_from_order(session, company, user, due_date="2026-09-30")
    assert result.ok
    assert (builder.input["delivery_date"], builder.input["items"][0]["quantity"]) == (None, 10)

  async def test_refuses_with_customer_vat_changed_when_the_customer_type_differs_from_the_order_snapshot(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    # Since validated as an EU business: the frozen 25 % line would pass the permitted-set gate but is no longer what
    # the customer should be charged.
    await order_customer(session, company, user, customer_type="eu_business", vat_number="DE123456789", vat_number_validated=True)
    await insert_order(session, company, user, status="confirmed", customer_type_snapshot="swedish_business", customer_vat_validated_snapshot=False)
    await insert_item(session, company)
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code) == (False, "SALES_ORDER_CUSTOMER_VAT_CHANGED")
    assert result.details == {
      "snapshot": {"customer_type": "swedish_business", "vat_number_validated": False},
      "current": {"customer_type": "eu_business", "vat_number_validated": True},
    }
    assert builder.calls == []
    assert await order_invoices(session) == []

  async def test_refuses_when_only_the_vat_number_validation_flag_changed_since_the_snapshot(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    await order_customer(session, company, user, customer_type="eu_business", vat_number_validated=True)
    await insert_order(session, company, user, status="confirmed", customer_type_snapshot="eu_business", customer_vat_validated_snapshot=False)
    await insert_item(session, company)
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code) == (False, "SALES_ORDER_CUSTOMER_VAT_CHANGED")
    assert builder.calls == []

  async def test_treats_a_null_validation_snapshot_as_false_and_passes_when_the_customer_still_matches(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    # customers.vat_number_validated is NOT NULL here (default false), the value the TS's null customer flag read as.
    await order_customer(session, company, user, customer_type="swedish_business", vat_number_validated=False)
    await insert_order(session, company, user, status="confirmed", customer_type_snapshot="swedish_business", customer_vat_validated_snapshot=None)
    await insert_item(session, company)
    result = await invoice_from_order(session, company, user)
    assert result.ok
    assert len(builder.calls) == 1

  async def test_passes_without_a_snapshot_check_when_the_order_carries_no_customer_type_snapshot(
    self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy
  ) -> None:
    await order_customer(session, company, user, customer_type="eu_business", vat_number_validated=True)
    await insert_order(session, company, user, status="confirmed", customer_type_snapshot=None, customer_vat_validated_snapshot=None)
    await insert_item(session, company)
    result = await invoice_from_order(session, company, user)
    assert result.ok
    assert len(builder.calls) == 1
    assert len(await order_invoices(session)) == 1

  async def test_propagates_a_builder_domain_failure_without_inserting(self, session: AsyncSession, company: UUID, user: User, builder: BuildSpy) -> None:
    await confirmed(session, company, user)
    builder.answer = BuildResult(ok=False, code="INVOICE_CREATE_VAT_RULE_VIOLATION", details={"attemptedRate": 25})
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code, result.details) == (False, "INVOICE_CREATE_VAT_RULE_VIOLATION", {"attemptedRate": 25})
    assert await order_invoices(session) == []

  async def test_deletes_the_draft_and_maps_the_over_invoice_trigger_when_the_line_insert_fails(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await confirmed(session, company, user)

    async def competing_invoice() -> None:
      await invoice_lines(session, company, user, ITEM_1, 5)

    # The pick saw all 10 remaining; a competing invoice takes 5 before the draft's lines are written.
    once_after(monkeypatch, build_invoice_write, "build_invoice_write_data", competing_invoice)
    result = await invoice_from_order(session, company, user)
    assert (result.ok, result.code) == (False, "SALES_ORDER_OVER_INVOICED")
    assert await order_invoices(session) == []

  async def test_deletes_the_draft_and_returns_the_raw_db_error_when_the_line_insert_fails_for_another_reason(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await confirmed(session, company, user)
    async with refuse(session, "invoice_items", "INSERT", 'null value in column "description"'):
      result = await invoice_from_order(session, company, user)
    assert result.ok is False and result.db_error is not None
    assert 'null value in column "description"' in str(result.db_error)
    assert await order_invoices(session) == []
