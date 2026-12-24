"""Port of src/lib/transactions/__tests__/parts-apply.test.ts (5): apply_transaction_split against the migrated database: what it
stores, which invoice each part is offered, when it marks the row, and what the payment match log records. The invoices are the TS's
pool rows; the ids they name exist nowhere, so the rows are written without foreign keys."""

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.ingest_world import failing_statement
from api.tests.fixtures.bankgiro_parts import KUND_AB, customer_invoice, part, supplier_invoice
from api.transactions.parts_apply import apply_transaction_split
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INV_1001, INV_1002, SI_TELE = str(uuid4()), str(uuid4()), str(uuid4())
# OCR 1001 -> 10017, 1002 -> 10025 (api.invoices.ocr_keys).
CUSTOMER_POOL = [customer_invoice(INV_1001, "1001", 500, KUND_AB), customer_invoice(INV_1002, "1002", 1000, KUND_AB)]
SUPPLIER_POOL = [
  supplier_invoice(SI_TELE, {"name": "Tele AB", "bankgiro": "5555-5555"}, 1200, supplier_invoice_number="INV-77", payment_reference="4711000000009")
]


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def apply(self, amount: int, parts: list[dict[str, Any]], pools: Any, **columns: Any) -> tuple[UUID, Any]:
    tx_id = await insert_transaction(self.session, self.company, self.user.id, amount=amount, **columns)
    tx = {"id": str(tx_id), "amount": amount, **columns}
    return tx_id, await apply_transaction_split(self.session, {"companyId": self.company, "userId": self.user.id, "tx": tx, "parts": parts, "pools": pools})

  async def rows(self, sql: str, tx_id: UUID) -> list[dict[str, Any]]:
    return [dict(r) for r in (await self.session.execute(text(sql), {"t": tx_id})).mappings()]

  async def parts(self, tx_id: UUID) -> list[tuple[Any, ...]]:
    rows = await self.rows("SELECT * FROM bank_transaction_parts WHERE transaction_id = :t ORDER BY seq", tx_id)
    return [tuple(str(r[k]) if r[k] is not None else None for k in ("seq", "amount", "suggested_invoice_id", "suggested_supplier_invoice_id")) for r in rows]

  async def marker(self, tx_id: UUID) -> tuple[Any, ...]:
    [row] = await self.rows("SELECT * FROM transactions WHERE id = :t", tx_id)
    columns = ("potential_match_method", "potential_match_confidence", "potential_invoice_id", "potential_supplier_invoice_id")
    return tuple(float(row[k]) if k.endswith("confidence") and row[k] is not None else row[k] for k in columns)

  async def log(self, tx_id: UUID) -> list[dict[str, Any]]:
    return await self.rows("SELECT * FROM payment_match_log WHERE transaction_id = :t", tx_id)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> AsyncIterator[World]:
  async with replica(session):
    yield World(session, company, user)


def suggestion(seq: int, invoice: str | None = None, supplier_invoice_id: str | None = None, reason: str | None = None) -> dict[str, Any]:
  return {"seq": seq, "suggested_invoice_id": invoice, "suggested_supplier_invoice_id": supplier_invoice_id, "suggestion_reason": reason}


async def test_a_complete_deposit_split_stores_the_parts_marks_the_row_and_logs_the_allocations(world: World) -> None:
  tx_id, result = await world.apply(
    1500,
    [part(amount=500, reference="10017"), part(amount=1000, invoice_numbers=["1002"])],
    {"customerInvoices": CUSTOMER_POOL, "supplierInvoices": SUPPLIER_POOL, "excludeInvoiceIds": set()},
    potential_invoice_id=uuid4(),
  )
  assert result == {"complete": True, "suggestions": [suggestion(1, INV_1001, reason="ocr_exact"), suggestion(2, INV_1002, reason="invoice_number")]}
  assert await world.parts(tx_id) == [("1", "500.00", INV_1001, None), ("2", "1000.00", INV_1002, None)]
  assert await world.marker(tx_id) == ("bankgiro_split", 0.95, None, None)
  [entry] = await world.log(tx_id)
  assert (entry["action"], float(entry["match_confidence"]), entry["match_method"], entry["invoice_id"]) == ("auto_suggested", 0.95, "bankgiro_split", None)
  assert entry["new_state"] == {"allocations": [{"seq": 1, "amount": 500, "invoice_id": INV_1001}, {"seq": 2, "amount": 1000, "invoice_id": INV_1002}]}


async def test_a_payout_whose_split_no_longer_explains_the_row_suggests_and_takes_the_old_marker_off(world: World) -> None:
  tx_id, result = await world.apply(
    -1500,
    [part(amount=-1200, reference="4711000000009"), part(amount=-300)],
    {"customerInvoices": CUSTOMER_POOL, "supplierInvoices": SUPPLIER_POOL},
    potential_match_method="bankgiro_split",
    potential_match_confidence=0.95,
  )
  assert result == {"complete": False, "suggestions": [suggestion(1, supplier_invoice_id=SI_TELE, reason="ocr_exact"), suggestion(2)]}
  assert await world.marker(tx_id) == (None, None, None, None)
  assert await world.log(tx_id) == []


async def test_a_decided_row_stores_the_parts_without_suggestions_and_touches_nothing_else(world: World) -> None:
  hint = uuid4()
  tx_id, result = await world.apply(1500, [part(amount=500, reference="10017"), part(amount=1000)], None, potential_invoice_id=hint)
  assert result == {"suggestions": None, "complete": False}
  assert await world.parts(tx_id) == [("1", "500.00", None, None), ("2", "1000.00", None, None)]
  assert await world.marker(tx_id) == (None, None, hint, None)
  assert await world.log(tx_id) == []


async def test_a_row_with_a_voucher_suggestion_keeps_its_method(world: World) -> None:
  tx_id, result = await world.apply(
    1500,
    [part(amount=500, reference="10017"), part(amount=1000, reference="10025")],
    {"customerInvoices": CUSTOMER_POOL, "supplierInvoices": []},
    potential_journal_entry_id=uuid4(),
    potential_match_method="auto_exact",
    potential_match_confidence=0.9,
    potential_invoice_id=uuid4(),
  )
  assert result["complete"] is True
  assert await world.marker(tx_id) == ("auto_exact", 0.9, None, None)


async def test_raises_when_the_marking_write_is_refused(world: World) -> None:
  async with failing_statement(world.session, "potential_match_method = ", "refused"):
    with pytest.raises(DBAPIError, match="refused"):
      await world.apply(
        1500,
        [part(amount=500, reference="10017"), part(amount=1000, reference="10025")],
        {"customerInvoices": CUSTOMER_POOL, "supplierInvoices": []},
      )
