"""Ports of src/app/api/transactions/[id]/parts/__tests__/route.test.ts (6), src/lib/transactions/__tests__/
parts-read.test.ts (6) and parts-read-large-split.test.ts (2): GET /transactions/{id}/parts and its reads.

The queued rows are inserted rows; the gateway's URL limit has no counterpart (one read by `= ANY(:ids)`), so the large
splits assert what the parts answer and that each side is read once.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.cash_world import hidden, statements
from api.tests.banking.conftest import insert_transaction
from api.tests.banking.match_fakes import insert_customer, insert_invoice, insert_supplier, insert_supplier_invoice
from api.tests.ledger.conftest import anonymous
from api.transactions.parts_read import batch_allocations_from_parts, read_transaction_parts
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def part(session: AsyncSession, company: UUID, tx_id: UUID, seq: int, amount: int, **columns: Any) -> UUID:
  values: dict[str, Any] = {
    "id": uuid4(),
    "company_id": company,
    "transaction_id": tx_id,
    "seq": seq,
    "amount": Decimal(amount),
    "currency": "SEK",
    "counterparty_name": "Kund AB",
    **columns,
  }
  cols = ", ".join(values)
  await session.execute(text(f"INSERT INTO bank_transaction_parts ({cols}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


class TestRoute:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"/transactions/{uuid4()}/parts")).status_code == 401

  async def test_returns_404_when_the_transaction_is_not_the_companys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    assert (await client.get(f"/transactions/{uuid4()}/parts")).status_code == 404

  async def test_returns_no_parts_and_no_suggestion_for_a_row_without_a_split(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await insert_transaction(session, company, user.id)
    res = await client.get(f"/transactions/{t}/parts")
    assert res.status_code == 200
    assert res.json()["data"] == {"parts": [], "batch_suggestion": None}

  async def test_returns_the_parts_in_the_banks_order_with_their_invoices_and_the_prefilled_batch(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await insert_transaction(session, company, user.id, amount=1500, potential_match_method="bankgiro_split")
    kund = await insert_customer(session, company, user.id, "Kund AB")
    bolaget = await insert_customer(session, company, user.id, "Bolaget AB")
    first = await insert_invoice(session, company, user.id, total=500, invoice_number="1001", customer_id=kund)
    second = await insert_invoice(session, company, user.id, total=1000, invoice_number="1002", status="overdue", customer_id=bolaget)
    await part(session, company, t, 2, 1000, invoice_numbers=["1002"], suggested_invoice_id=second, suggestion_reason="invoice_number")
    part_id = await part(
      session,
      company,
      t,
      1,
      500,
      counterparty_org_number="5560160680",
      counterparty_account="5050-1055",
      reference="10017",
      suggested_invoice_id=first,
      suggestion_reason="ocr_exact",
    )

    res = await client.get(f"/transactions/{t}/parts")

    assert res.status_code == 200
    data = res.json()["data"]
    assert data["parts"][0] == {
      "part_id": str(part_id),
      "seq": 1,
      "amount": 500,
      "currency": "SEK",
      "counterparty_name": "Kund AB",
      "counterparty_org_number": "5560160680",
      "counterparty_account": "5050-1055",
      "reference": "10017",
      "invoice_numbers": [],
      "message": None,
      "suggestion_reason": "ocr_exact",
      "suggested_invoice": {
        "kind": "customer_invoice",
        "invoice_id": str(first),
        "invoice_number": "1001",
        "counterparty_name": "Kund AB",
        "remaining_amount": 500,
        "currency": "SEK",
      },
    }
    assert [data["parts"][1][k] for k in ("seq", "amount", "invoice_numbers", "suggestion_reason")] == [2, 1000, ["1002"], "invoice_number"]
    assert data["parts"][1]["suggested_invoice"]["invoice_id"] == str(second)
    assert data["parts"][1]["suggested_invoice"]["counterparty_name"] == "Bolaget AB"
    assert data["batch_suggestion"] == {
      "allocations": [
        {"kind": "customer_invoice", "invoice_id": str(first), "amount": 500},
        {"kind": "customer_invoice", "invoice_id": str(second), "amount": 1000},
      ]
    }

  async def test_drops_a_suggestion_no_longer_open_and_then_offers_no_batch_and_reads_supplier_invoices_for_a_payout(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await insert_transaction(session, company, user.id, amount=-1500, potential_match_method="bankgiro_split")
    tele2 = await insert_supplier(session, company, user.id, name="Tele2")
    is_open = await insert_supplier_invoice(session, company, user.id, total=1200, status="approved", supplier_id=tele2, supplier_invoice_number="INV-77")
    paid = await insert_supplier_invoice(session, company, user.id, total=300, remaining_amount=0, status="paid", supplier_id=tele2)
    await part(session, company, t, 1, -1200, suggested_supplier_invoice_id=is_open, suggestion_reason="ocr_exact")
    await part(session, company, t, 2, -300, suggested_supplier_invoice_id=paid, suggestion_reason="invoice_number")

    data = (await client.get(f"/transactions/{t}/parts")).json()["data"]

    assert data["parts"][0]["suggested_invoice"] == {
      "kind": "supplier_invoice",
      "invoice_id": str(is_open),
      "invoice_number": "INV-77",
      "counterparty_name": "Tele2",
      "remaining_amount": 1200,
      "currency": "SEK",
    }
    assert data["parts"][1]["suggested_invoice"] is None
    assert data["parts"][1]["suggestion_reason"] is None
    assert data["batch_suggestion"] is None

  async def test_offers_no_batch_for_parts_without_the_split_marker_even_when_every_part_has_a_suggestion(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await insert_transaction(session, company, user.id, amount=500)
    invoice = await insert_invoice(session, company, user.id, total=500)
    await part(session, company, t, 1, 500, suggested_invoice_id=invoice, suggestion_reason="ocr_exact")
    data = (await client.get(f"/transactions/{t}/parts")).json()["data"]
    assert len(data["parts"]) == 1
    assert data["batch_suggestion"] is None


class TestBatchAllocationsFromParts:
  async def test_turns_a_fully_suggested_split_into_one_allocation_per_part(self) -> None:
    assert batch_allocations_from_parts(
      [
        {"amount": 500, "suggested_invoice_id": "inv-1", "suggested_supplier_invoice_id": None},
        {"amount": Decimal("1000.00"), "suggested_invoice_id": "inv-2", "suggested_supplier_invoice_id": None},
      ]
    ) == [
      {"kind": "customer_invoice", "invoice_id": "inv-1", "amount": 500},
      {"kind": "customer_invoice", "invoice_id": "inv-2", "amount": 1000},
    ]
    assert batch_allocations_from_parts(
      [
        {"amount": -1200, "suggested_invoice_id": None, "suggested_supplier_invoice_id": "si-1"},
        {"amount": -300, "suggested_invoice_id": None, "suggested_supplier_invoice_id": "si-2"},
      ]
    ) == [
      {"kind": "supplier_invoice", "supplier_invoice_id": "si-1", "amount": 1200},
      {"kind": "supplier_invoice", "supplier_invoice_id": "si-2", "amount": 300},
    ]

  async def test_offers_nothing_for_an_incomplete_split_a_mixed_one_or_no_parts(self) -> None:
    customer = {"amount": 500, "suggested_invoice_id": "inv-1", "suggested_supplier_invoice_id": None}
    assert batch_allocations_from_parts([customer, {"amount": 1000, "suggested_invoice_id": None, "suggested_supplier_invoice_id": None}]) is None
    assert batch_allocations_from_parts([customer, {"amount": 1000, "suggested_invoice_id": None, "suggested_supplier_invoice_id": "si-1"}]) is None
    assert batch_allocations_from_parts([]) is None


class TestReadTransactionParts:
  async def test_reads_nothing_but_the_parts_for_a_row_whose_parts_carry_no_suggestion(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await insert_transaction(session, company, user.id, amount=1000)
    await part(session, company, t, 2, 500)
    await part(session, company, t, 1, 500)
    async with statements(session) as seen:
      parts = await read_transaction_parts(session, company, t)
    assert [(p["seq"], p["amount"], p["suggested_invoice"]) for p in parts] == [(1, 500, None), (2, 500, None)]
    assert len(seen) == 1

  async def test_raises_on_a_refused_read_instead_of_answering_no_split(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await insert_transaction(session, company, user.id)
    async with hidden(session, "bank_transaction_parts"):
      with pytest.raises(DBAPIError):
        await read_transaction_parts(session, company, t)

  async def test_names_the_suggested_invoice_and_drops_one_that_is_no_longer_open(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await insert_transaction(session, company, user.id, amount=1500)
    kund = await insert_customer(session, company, user.id, "Kund AB")
    is_open = await insert_invoice(
      session, company, user.id, total=800, remaining_amount=500, paid_amount=300, status="partially_paid", invoice_number="1001", customer_id=kund
    )
    paid = await insert_invoice(session, company, user.id, total=500, remaining_amount=0, status="paid", invoice_number="1002", customer_id=kund)
    draft = await insert_invoice(session, company, user.id, total=500, status="draft", invoice_number="1003", customer_id=kund)
    await part(session, company, t, 1, 500, suggested_invoice_id=is_open, suggestion_reason="ocr_exact")
    await part(session, company, t, 2, 500, suggested_invoice_id=paid, suggestion_reason="amount_only")
    # The foreign key nulls a deleted invoice's suggestion, so the TS's vanished invoice is one that is not open yet.
    await part(session, company, t, 3, 500, suggested_invoice_id=draft, suggestion_reason="invoice_number")
    parts = await read_transaction_parts(session, company, t)
    assert parts[0]["suggested_invoice"] == {
      "kind": "customer_invoice",
      "invoice_id": str(is_open),
      "invoice_number": "1001",
      "counterparty_name": "Kund AB",
      "remaining_amount": 500,
      "currency": "SEK",
    }
    assert parts[0]["suggestion_reason"] == "ocr_exact"
    assert parts[1]["suggested_invoice"] is None
    assert parts[1]["suggestion_reason"] is None
    assert parts[2]["suggested_invoice"] is None

  async def test_labels_a_supplier_invoice_without_its_own_number_by_its_arrival_number(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await insert_transaction(session, company, user.id, amount=-300)
    invoice = await insert_supplier_invoice(session, company, user.id, total=300, supplier_name="Elbolaget AB", supplier_invoice_number=None, arrival_number=12)
    await part(session, company, t, 1, -300, suggested_supplier_invoice_id=invoice, suggestion_reason="amount_only")
    [only] = await read_transaction_parts(session, company, t)
    assert only["amount"] == -300
    assert only["suggested_invoice"] == {
      "kind": "supplier_invoice",
      "invoice_id": str(invoice),
      "invoice_number": "LF-12",
      "counterparty_name": "Elbolaget AB",
      "remaining_amount": 300,
      "currency": "SEK",
    }


class TestSplitOfManyParts:
  PARTS = 250

  async def test_names_the_suggested_invoice_of_every_part_of_a_large_deposit(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await insert_transaction(session, company, user.id, amount=1)
    kund = await insert_customer(session, company, user.id, "Kund")
    last = None
    for n in range(1, self.PARTS + 1):
      # The last one was paid since ingest: it is no longer offered.
      status = "paid" if n == self.PARTS else "sent"
      last = await insert_invoice(session, company, user.id, total=100 + n, status=status, invoice_number=str(30000 + n), customer_id=kund)
      await part(session, company, t, n, 100 + n, suggested_invoice_id=last, suggestion_reason="ocr_exact")
    async with statements(session) as seen:
      parts = await read_transaction_parts(session, company, t)
    assert len(parts) == self.PARTS
    assert [p["suggested_invoice"]["invoice_number"] for p in parts if p["suggested_invoice"]] == [str(30000 + n) for n in range(1, self.PARTS)]
    assert parts[-1]["suggested_invoice"] is None
    assert len(seen) == 2

  async def test_names_the_suggested_supplier_invoice_of_every_part_of_a_large_payout(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await insert_transaction(session, company, user.id, amount=-1)
    supplier = await insert_supplier(session, company, user.id)
    for n in range(1, self.PARTS + 1):
      invoice = await insert_supplier_invoice(
        session, company, user.id, total=100 + n, status="approved", supplier_id=supplier, supplier_invoice_number=None, arrival_number=n
      )
      await part(session, company, t, n, -(100 + n), suggested_supplier_invoice_id=invoice, suggestion_reason="ocr_exact")
    async with statements(session) as seen:
      parts = await read_transaction_parts(session, company, t)
    assert [p["suggested_invoice"]["invoice_number"] for p in parts if p["suggested_invoice"]] == [f"LF-{n}" for n in range(1, self.PARTS + 1)]
    assert len(seen) == 2
