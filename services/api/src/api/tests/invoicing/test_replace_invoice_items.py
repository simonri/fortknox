"""Port of src/lib/invoices/__tests__/replace-invoice-items.test.ts (12 cases, 11 ported): replace_invoice_items over a
real draft's invoice_items. The TS harness queued the snapshot, delete and insert answers; here a failing statement is
a constraint the new rows break (the replace insert), a refusing trigger (the restore insert, the delete) or a table
the snapshot read cannot find. Rows with an order link are written with FK enforcement off, as the harness never
checked the kundorder rows exist.

Not ported: "refuses at the delete stage when the snapshot read returns no rows at all (null, no error)". A SELECT
answers a list, possibly empty, never PostgREST's `data: null` without an error, so the state cannot arise; the empty
draft is "reports restored: true when the draft had no items to begin with".
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from api.invoices.drafts import insert_invoice_items, replace_invoice_items
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.invoicing.conftest import insert_invoice, refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORDER_LINE_1 = "d1000000-0000-4000-8000-000000000001"
ORDER_LINE_2 = "d1000000-0000-4000-8000-000000000002"


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimmar",
    "quantity": 1,
    "unit": "tim",
    "unit_price": 1000,
    "discount_percent": 0,
    "line_total": 1000,
    "vat_rate": 25,
    "vat_amount": 250,
    "article_id": None,
    "article_number": None,
    "revenue_account": None,
    "sales_order_item_id": None,
    "deduction_type": None,
    "deduction_amount": 0,
    "labor_hours": None,
    "work_type": None,
    "housing_designation": None,
    "apartment_number": None,
    "brf_org_number": None,
    "accrual_period_start": None,
    "accrual_period_end": None,
    "accrual_balance_account": None,
    "dimensions": {},
    **overrides,
  }


def stored(**overrides: Any) -> dict[str, Any]:
  """storedRow: a line already on the draft."""
  return make_item(**{"description": "Gammal rad", "quantity": 2, "unit": "st", "unit_price": 500, **overrides})


async def draft(session: AsyncSession, company: UUID, user: User, rows: list[dict[str, Any]]) -> str:
  invoice_id = str(await insert_invoice(session, company, user.id))
  async with replica(session):
    await insert_invoice_items(session, invoice_id, rows)
  return invoice_id


async def lines(session: AsyncSession, invoice_id: str) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT description, sort_order, sales_order_item_id FROM invoice_items WHERE invoice_id = CAST(:i AS uuid) ORDER BY sort_order, created_at"),
    {"i": invoice_id},
  )
  return [dict(r) for r in rows.mappings()]


@asynccontextmanager
async def unreadable_items(session: AsyncSession) -> AsyncIterator[None]:
  """The snapshot read fails (the TS's `{ error: selectBoom }`): the table is out of reach for the block."""
  await session.execute(text("ALTER TABLE invoice_items RENAME TO invoice_items_away"))
  try:
    yield
  finally:
    await session.execute(text("ALTER TABLE invoice_items_away RENAME TO invoice_items"))


GUARD_MESSAGE = "Fakturan är skapad från en kundorder och ändringen skulle tappa kopplingen till orderraderna."


def is_guard(result: Any) -> bool:
  return (result.ok, result.stage, result.code, result.message_sv) == (False, "guard", "INVOICE_UPDATE_DROPS_ORDER_LINK", GUARD_MESSAGE)


async def replace(session: AsyncSession, invoice_id: str, items: list[dict[str, Any]]) -> Any:
  async with replica(session):
    return await replace_invoice_items(session, invoice_id, items)


class TestOrderLinkGuard:
  async def test_refuses_before_deleting_when_the_new_lines_drop_a_sales_order_item_id_link(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [stored(sales_order_item_id=ORDER_LINE_1)])
    result = await replace(session, inv, [make_item(sales_order_item_id=None)])
    assert is_guard(result)
    assert [line["description"] for line in await lines(session, inv)] == ["Gammal rad"]

  async def test_proceeds_when_every_existing_link_is_kept_on_the_new_lines(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [stored(sales_order_item_id=ORDER_LINE_1), stored(sort_order=1, sales_order_item_id=ORDER_LINE_2)])
    # Reordered and with an extra unlinked line: still covers both links.
    result = await replace(
      session,
      inv,
      [
        make_item(sort_order=0, sales_order_item_id=ORDER_LINE_2),
        make_item(sort_order=1, description="Fri rad", sales_order_item_id=None),
        make_item(sort_order=2, sales_order_item_id=ORDER_LINE_1),
      ],
    )
    assert result.ok is True
    assert [str(line["sales_order_item_id"]) if line["sales_order_item_id"] else None for line in await lines(session, inv)] == [
      ORDER_LINE_2,
      None,
      ORDER_LINE_1,
    ]

  async def test_proceeds_when_the_draft_carries_no_order_links_at_all(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [stored(), stored(sort_order=1)])
    result = await replace(session, inv, [make_item(description="Ny rad")])
    assert result.ok is True
    assert [line["description"] for line in await lines(session, inv)] == ["Ny rad"]

  async def test_compares_links_as_a_multiset_two_rows_on_the_same_order_line_need_two_links_back(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    inv = await draft(session, company, user, [stored(sales_order_item_id=ORDER_LINE_1), stored(sort_order=1, sales_order_item_id=ORDER_LINE_1)])
    assert is_guard(await replace(session, inv, [make_item(sales_order_item_id=ORDER_LINE_1)]))
    assert len(await lines(session, inv)) == 2

    kept = await replace(session, inv, [make_item(sales_order_item_id=ORDER_LINE_1), make_item(sort_order=1, sales_order_item_id=ORDER_LINE_1)])
    assert kept.ok is True
    assert [line["description"] for line in await lines(session, inv)] == ["Konsulttimmar", "Konsulttimmar"]

  async def test_refuses_when_a_link_is_swapped_for_a_different_order_line(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [stored(sales_order_item_id=ORDER_LINE_1)])
    assert is_guard(await replace(session, inv, [make_item(sales_order_item_id=ORDER_LINE_2)]))
    assert [line["description"] for line in await lines(session, inv)] == ["Gammal rad"]

  async def test_fails_closed_before_deleting_when_the_snapshot_could_not_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Without the snapshot the link multiset is unknown: a draft that may carry order links must not be emptied on a
    # guess.
    inv = await draft(session, company, user, [stored(sales_order_item_id=ORDER_LINE_1)])
    async with unreadable_items(session):
      result = await replace_invoice_items(session, inv, [make_item()])
    assert (result.ok, result.stage) == (False, "delete")
    assert result.error is not None
    assert [line["description"] for line in await lines(session, inv)] == ["Gammal rad"]


class TestReplaceInvoiceItems:
  async def test_replaces_the_rows_and_stamps_invoice_id_on_the_happy_path(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [stored()])
    result = await replace_invoice_items(session, inv, [make_item(description="Ny rad")])
    assert result.ok is True
    assert [line["description"] for line in await lines(session, inv)] == ["Ny rad"]

  async def test_restores_the_snapshotted_rows_when_the_insert_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [stored(), stored(sort_order=1, description="Rad 2")])
    before = (await session.execute(text("SELECT id FROM invoice_items WHERE invoice_id = CAST(:i AS uuid)"), {"i": inv})).scalars().all()
    # A NOT NULL violation (23502), the TS's insertBoom.
    result = await replace_invoice_items(session, inv, [make_item(description=None)])
    assert (result.ok, result.stage, result.restored) == (False, "insert", True)
    assert result.error is not None
    assert [line["description"] for line in await lines(session, inv)] == ["Gammal rad", "Rad 2"]
    # Server-generated columns stripped: the restored rows are new rows on the same invoice.
    after = (await session.execute(text("SELECT id FROM invoice_items WHERE invoice_id = CAST(:i AS uuid)"), {"i": inv})).scalars().all()
    assert set(after).isdisjoint(before)

  async def test_reports_restored_false_when_the_restore_insert_also_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [stored()])
    async with refuse(session, "invoice_items", "INSERT", "restore boom"):
      result = await replace_invoice_items(session, inv, [make_item()])
    assert (result.ok, result.stage, result.restored) == (False, "insert", False)

  async def test_reports_restored_true_when_the_draft_had_no_items_to_begin_with(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [])
    result = await replace_invoice_items(session, inv, [make_item(description=None)])
    assert (result.ok, result.stage, result.restored) == (False, "insert", True)
    assert await lines(session, inv) == []

  async def test_stops_at_the_delete_stage_without_touching_inserts_when_the_delete_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await draft(session, company, user, [stored()])
    async with refuse(session, "invoice_items", "DELETE", "delete boom"):
      result = await replace_invoice_items(session, inv, [make_item(description="Ny rad")])
    assert (result.ok, result.stage) == (False, "delete")
    assert "delete boom" in str(result.error)
    assert [line["description"] for line in await lines(session, inv)] == ["Gammal rad"]
