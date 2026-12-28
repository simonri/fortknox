"""The seams the match-batch suites of src/lib/transactions/__tests__ mock, for match_transaction_batch
(api.transactions.match_batch): the book-first steps and the match_batch_allocate RPC answer what a case says and record
every call in order. The rows the batch reads itself (the bank row, the invoices, the links) are database rows."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.invoices import sale_first
from api.models.user import User
from api.reconciliation import match_batch_allocate as match_batch_rpc
from api.supplier_invoices import registration_first
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.match_fakes import insert_invoice, insert_supplier_invoice
from api.transactions.match_batch import match_transaction_batch
from sqlalchemy.ext.asyncio import AsyncSession

NOTHING_BOOKED: dict[str, Any] = {"ok": True, "journalEntryIds": {}, "postedJournalEntryIds": {}, "warnings": []}


def customer(invoice_id: Any, amount: Any) -> dict[str, Any]:
  return {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": amount}


def supplier(supplier_invoice_id: Any, amount: Any) -> dict[str, Any]:
  return {"kind": "supplier_invoice", "supplier_invoice_id": str(supplier_invoice_id), "amount": amount}


@dataclass
class BatchWorld:
  session: AsyncSession
  company: UUID
  user: User
  # (step, what it was handed), in call order.
  calls: list[tuple[str, Any]] = field(default_factory=list)
  registration_plan: dict[str, Any] = field(default_factory=lambda: {"ok": True, "plans": []})
  registration_booking: dict[str, Any] = field(default_factory=lambda: dict(NOTHING_BOOKED))
  sale_plan: Any = field(default_factory=sale_first.SaleFirstBatchPlan)
  sale_booking: Any = field(default_factory=sale_first.SaleFirstBatchBooking)
  rpc_answer: dict[str, Any] = field(default_factory=lambda: {"ok": False, "code": "BATCH_RPC_FAILED"})
  settlement_date: Callable[[], Awaitable[str | None]] | None = None

  def steps(self) -> list[str]:
    return [step for step, _ in self.calls]

  def handed(self, step: str) -> list[Any]:
    return [value for name, value in self.calls if name == step]

  async def row(self, amount: Any, day: date = date(2026, 5, 12), **columns: Any) -> UUID:
    async with replica(self.session):
      return await insert_transaction(self.session, self.company, self.user.id, amount=Decimal(str(amount)), tx_date=day, **columns)

  async def invoice(self, total: Any = 1000, **columns: Any) -> str:
    return str(await insert_invoice(self.session, self.company, self.user.id, total=total, **columns))

  async def supplier_invoice(self, total: Any = 1000, **columns: Any) -> str:
    return str(await insert_supplier_invoice(self.session, self.company, self.user.id, total=total, **columns))

  async def run(self, tx_id: Any, allocations: list[dict[str, Any]], *, dry_run: bool = False) -> Any:
    log = structlog.get_logger()
    return await match_transaction_batch(self.session, self.company, self.user.id, log, str(tx_id), {"allocations": allocations}, dry_run=dry_run)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> BatchWorld:
  # The kontantmetoden check refuses a batch whose company has no accounting method on record (accounted#58).
  await set_settings(session, company, accounting_method="accrual")
  w = BatchWorld(session, company, user)

  async def plan_registrations(_ctx: Any, ids: list[str], *, settlement_date: Any) -> Any:
    w.calls.append(("plan_registrations", ids))
    w.settlement_date = settlement_date
    return w.registration_plan

  async def book_registrations(_ctx: Any, plans: Any) -> Any:
    w.calls.append(("book_registrations", plans))
    return w.registration_booking

  async def plan_sales(_ctx: Any, ids: list[str], settlement_date: Any) -> Any:
    w.calls.append(("plan_sales", ids))
    w.settlement_date = settlement_date
    return w.sale_plan

  async def book_sales(_ctx: Any, plans: Any) -> Any:
    w.calls.append(("book_sales", plans))
    return w.sale_booking

  async def rpc(_session: Any, tx_id: Any, allocations: Any, _company: Any, _user: Any = None, **_lines: Any) -> Any:
    w.calls.append(("rpc", (tx_id, allocations)))
    return w.rpc_answer

  monkeypatch.setattr(registration_first, "plan_registrations_before_batch_settlement", plan_registrations)
  monkeypatch.setattr(registration_first, "book_registrations_before_batch_settlement", book_registrations)
  monkeypatch.setattr(sale_first, "plan_sales_before_batch_settlement", plan_sales)
  monkeypatch.setattr(sale_first, "book_sales_before_batch_settlement", book_sales)
  monkeypatch.setattr(match_batch_rpc, "match_batch_allocate", rpc)
  return w
