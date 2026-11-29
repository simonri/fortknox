"""Port of src/lib/invoices/__tests__/clear-settled-invoice-suggestions.test.ts (5 cases) against real transactions
rows: the TS asserted the query builder's filters, here the rows those filters reach (and spare) are asserted. The
queued `{ error }` is an UPDATE the database refuses. Two Fortknox cases cover clearSettledBatchAllocationSuggestions
(clear-settled-batch-allocations.ts), which had no test file of its own."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.clear_settled import clear_settled_batch_allocation_suggestions, clear_settled_invoice_suggestions
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.invoicing.conftest import insert_invoice, refuse
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


async def insert_tx(session: AsyncSession, company_id: UUID, user_id: UUID, **columns: Any) -> UUID:
  values: dict[str, Any] = {
    "id": uuid4(),
    "user_id": user_id,
    "company_id": company_id,
    "date": date(2026, 3, 1),
    "description": "Bankrad",
    "amount": Decimal(-1000),
    "currency": "SEK",
    **columns,
  }
  await session.execute(text(f"INSERT INTO transactions ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def pointers(session: AsyncSession, tx_id: UUID) -> dict[str, Any]:
  row = await session.execute(text("SELECT potential_invoice_id, potential_supplier_invoice_id FROM transactions WHERE id = :id"), {"id": tx_id})
  return dict(row.mappings().one())


async def test_nulls_potential_supplier_invoice_id_on_every_other_transaction_of_the_company(session: AsyncSession, company: UUID, user: User) -> None:
  other_company = await make_company(session, user, name="Annat AB", active=False)
  si = await insert_supplier_invoice(session, company, user.id)
  source = await insert_tx(session, company, user.id, potential_supplier_invoice_id=si)
  other = await insert_tx(session, company, user.id, potential_supplier_invoice_id=si)
  foreign_si = await insert_supplier_invoice(session, other_company, user.id)
  foreign = await insert_tx(session, other_company, user.id, potential_supplier_invoice_id=foreign_si)

  await clear_settled_invoice_suggestions(session, company, "supplier_invoice", si, {"exceptTransactionId": str(source)})

  assert (await pointers(session, other))["potential_supplier_invoice_id"] is None
  assert (await pointers(session, source))["potential_supplier_invoice_id"] == si
  assert (await pointers(session, foreign))["potential_supplier_invoice_id"] == foreign_si


async def test_nulls_only_potential_invoice_id_for_kind_invoice(session: AsyncSession, company: UUID, user: User) -> None:
  inv = await insert_invoice(session, company, user.id, status="sent", invoice_number="1")
  si = await insert_supplier_invoice(session, company, user.id)
  tx = await insert_tx(session, company, user.id, potential_invoice_id=inv, potential_supplier_invoice_id=si)

  await clear_settled_invoice_suggestions(session, company, "invoice", inv)

  assert await pointers(session, tx) == {"potential_invoice_id": None, "potential_supplier_invoice_id": si}


async def test_omits_the_neq_filter_when_no_except_transaction_id_is_given(session: AsyncSession, company: UUID, user: User) -> None:
  inv = await insert_invoice(session, company, user.id, status="sent", invoice_number="1")
  first = await insert_tx(session, company, user.id, potential_invoice_id=inv)
  await clear_settled_invoice_suggestions(session, company, "invoice", inv)
  assert (await pointers(session, first))["potential_invoice_id"] is None

  second = await insert_tx(session, company, user.id, potential_invoice_id=inv)
  await clear_settled_invoice_suggestions(session, company, "invoice", inv, {"exceptTransactionId": None})
  assert (await pointers(session, second))["potential_invoice_id"] is None


async def test_never_widens_the_write_beyond_the_settled_invoice_own_pointer(session: AsyncSession, company: UUID, user: User) -> None:
  si = await insert_supplier_invoice(session, company, user.id)
  other_si = await insert_supplier_invoice(session, company, user.id)
  source = await insert_tx(session, company, user.id, potential_supplier_invoice_id=si)
  unrelated = await insert_tx(session, company, user.id, potential_supplier_invoice_id=other_si)
  confirmed = await insert_tx(session, company, user.id, supplier_invoice_id=si)
  empty = await insert_tx(session, company, user.id)

  await clear_settled_invoice_suggestions(session, company, "supplier_invoice", si, {"exceptTransactionId": str(source)})

  assert (await pointers(session, unrelated))["potential_supplier_invoice_id"] == other_si
  linked = await session.execute(text("SELECT supplier_invoice_id FROM transactions WHERE id = :id"), {"id": confirmed})
  assert linked.scalar_one() == si
  assert await pointers(session, empty) == {"potential_invoice_id": None, "potential_supplier_invoice_id": None}


async def test_logs_and_resolves_when_the_update_fails(session: AsyncSession, company: UUID, user: User) -> None:
  si = await insert_supplier_invoice(session, company, user.id)
  tx = await insert_tx(session, company, user.id, potential_supplier_invoice_id=si)
  async with refuse(session, "transactions", "UPDATE", "permission denied"):
    with capture_logs() as logs:
      assert await clear_settled_invoice_suggestions(session, company, "supplier_invoice", si) is None
  warnings = [entry for entry in logs if entry["log_level"] == "warning"]
  assert len(warnings) == 1
  assert warnings[0]["event"] == "failed to clear settled invoice suggestions"
  assert warnings[0]["companyId"] == str(company)
  assert warnings[0]["invoiceId"] == str(si)
  assert warnings[0]["reason"] == "permission denied"
  # The request transaction survives: the savepoint absorbed the refusal.
  assert (await pointers(session, tx))["potential_supplier_invoice_id"] == si


async def test_batch_clears_every_fully_paid_allocation_except_the_source(session: AsyncSession, company: UUID, user: User) -> None:
  inv = await insert_invoice(session, company, user.id, status="paid", invoice_number="1")
  si = await insert_supplier_invoice(session, company, user.id, status="paid")
  source = await insert_tx(session, company, user.id, potential_invoice_id=inv, potential_supplier_invoice_id=si)
  other = await insert_tx(session, company, user.id, potential_invoice_id=inv, potential_supplier_invoice_id=si)

  await clear_settled_batch_allocation_suggestions(
    session,
    company,
    [
      {"kind": "customer_invoice", "invoice_id": str(inv), "status": "paid"},
      {"kind": "supplier_invoice", "supplier_invoice_id": str(si), "status": "paid"},
    ],
    str(source),
  )

  assert await pointers(session, other) == {"potential_invoice_id": None, "potential_supplier_invoice_id": None}
  assert await pointers(session, source) == {"potential_invoice_id": inv, "potential_supplier_invoice_id": si}


async def test_batch_leaves_partially_paid_and_idless_allocations_alone(session: AsyncSession, company: UUID, user: User) -> None:
  inv = await insert_invoice(session, company, user.id, status="partially_paid", invoice_number="1")
  si = await insert_supplier_invoice(session, company, user.id)
  other = await insert_tx(session, company, user.id, potential_invoice_id=inv, potential_supplier_invoice_id=si)

  await clear_settled_batch_allocation_suggestions(
    session,
    company,
    [
      {"kind": "customer_invoice", "invoice_id": str(inv), "status": "partially_paid"},
      {"kind": "supplier_invoice", "supplier_invoice_id": None, "status": "paid"},
      {"kind": "supplier_invoice", "invoice_id": str(si), "status": "paid"},
    ],
    str(uuid4()),
  )

  assert await pointers(session, other) == {"potential_invoice_id": inv, "potential_supplier_invoice_id": si}
