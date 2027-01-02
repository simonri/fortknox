"""The rows the worklist's reads answer from, and its reads made to fail."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.worklist import failed_reads
from api.tests.banking.ingest_world import failing_statement
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.reports.conftest import Books

OTHER = uuid4()
"""A company whose rows must never count."""


class Work(Books):
  async def member(self, role: str = "member") -> UUID:
    user_id = await insert_user(self.session)
    await insert_company_member(self.session, self.company_id, user_id, role)
    return user_id

  async def supplier(self, name: str = "Leverantören AB", **columns: Any) -> str:
    return await self.insert("suppliers", name=name, supplier_type="swedish_business", **columns)

  _arrival = 0

  async def supplier_invoice(self, supplier_id: str | None = None, *, total: Any = 5000, **columns: Any) -> str:
    """A registered invoice due 2026-10-31 that owes all of `total`."""
    self._arrival += 1
    row = {"invoice_date": "2026-10-10", "due_date": "2026-10-31", "status": "registered", "currency": "SEK", "is_credit_note": False}
    amounts = {"subtotal": total, "vat_amount": 0, "total": total, "paid_amount": 0, "remaining_amount": total}
    number = {"arrival_number": self._arrival, "supplier_invoice_number": f"F-{self._arrival}"}
    return await self.insert("supplier_invoices", supplier_id=supplier_id or await self.supplier(), **{**row, **amounts, **number, **columns})

  async def owed(self, customer_id: str, number: str, total: Any, **columns: Any) -> str:
    """A sent invoice that owes all of `total`."""
    return await self.invoice(customer_id, number, total, **{"remaining_amount": total, "total_sek": total, **columns})

  async def bank_row(self, amount: Any, day: str = "2026-10-12", **columns: Any) -> str:
    return await self.insert("transactions", **{"date": day, "description": "Bankrad", "amount": amount, "currency": "SEK", "is_ignored": False, **columns})

  async def document(self, **columns: Any) -> str:
    name = str(uuid4())
    row = {"file_name": name, "storage_path": name, "file_size_bytes": 1, "mime_type": "application/pdf", "sha256_hash": name}
    return await self.insert("document_attachments", **{**row, **columns})

  async def payment_order(self, status: str = "draft", **columns: Any) -> str:
    row = {
      "purpose": "supplier_invoice",
      "amount": 100,
      "currency": "SEK",
      "requested_execution_date": "2026-11-20",
      "cash_account_id": str(uuid4()),
      "debtor_snapshot": {},
      "payee_type": "bankgiro",
      "payee_bankgiro": "50501055",
      "payee_name": "Leverantören AB",
      "payee_source": "supplier",
      "reference_type": "message",
      "reference": "F-1",
      "idempotency_key": str(uuid4()),
      "provider": "open_payments",
      "supplier_invoice_id": str(uuid4()),
    }
    return await self.insert("payment_orders", **{**row, "status": status, **columns})

  async def batch(self, operation_type: str, *items: dict[str, Any]) -> str:
    """A pending daily batch."""
    return await self.insert("pending_operations", operation_type=operation_type, title="Dagens", params={"items": list(items)}, actor_type="cron")

  async def claim(self, name: str, amount: Any, day: str, employee_id: str | None = None, **columns: Any) -> str:
    """A registered utlägg, an employee's or the owner's."""
    liability = "2820" if employee_id else "2893"
    row = {"claimant_name": name, "employee_id": employee_id, "liability_account": liability, "description": "Kvitto", "expense_account": "5410"}
    return await self.insert("expense_claims", **{**row, "expense_date": day, "amount_sek": Decimal(str(amount)), **columns})

  @asynccontextmanager
  async def unreadable(self, needle: str) -> AsyncIterator[None]:
    """Every statement with `needle` in it fails."""
    async with failing_statement(self.session, needle):
      yield


class LogLines:
  """The worklist's log lines, as (message, fields)."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.errors: list[tuple[str, dict[str, Any]]] = []
    self.warnings: list[tuple[str, dict[str, Any]]] = []
    for level, lines in (("error", self.errors), ("warn", self.warnings)):
      monkeypatch.setattr(failed_reads.log, level, self._record(lines))

  @staticmethod
  def _record(lines: list[tuple[str, dict[str, Any]]]) -> Callable[..., None]:
    return lambda message, fields=None: lines.append((message, fields or {}))
