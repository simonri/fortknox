"""Rows for the readers of recorded links (test_record_links.py, test_voucher_links.py): the TS queued one answer per
query; here each is a real row, seeded with foreign keys and triggers off so a case builds only the rows it reads."""

import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# What the schema requires of a row beyond the columns a case names.
REQUIRED: dict[str, dict[str, Any]] = {
  "transactions": {"date": "2026-10-28", "description": "Bankrad", "amount": -100},
  "transaction_voucher_links": {"allocated_amount": 100},
  "document_attachments": {"storage_path": "documents/x.pdf", "file_name": "x.pdf", "sha256_hash": "a" * 64},
  "invoices": {"customer_id": str(uuid4()), "invoice_date": "2026-10-01", "due_date": "2026-10-31", "status": "sent"},
  "supplier_invoices": {"supplier_id": str(uuid4()), "invoice_date": "2026-10-01", "due_date": "2026-10-31"},
  "invoice_payments": {"payment_date": "2026-10-28", "amount": 100},
  "supplier_invoice_payments": {"payment_date": "2026-10-28", "amount": 100},
  "account_reconciliation_settlements": {"account_number": "1630", "amount": 0},
}
# The tables with no user column, and the one that names it otherwise.
NO_USER = {"invoice_underlag", "invoice_attachments", "skattekonto_transactions", "account_reconciliation_settlements"}
# Uniqueness across companies, which a row's twin breaks on purpose.
CROSS_COMPANY_UNIQUE = (
  "transaction_voucher_links_tx_je_unique",
  "invoice_attachments_invoice_document_key",
  "invoice_underlag_invoice_document_key",
  "counterparty_setoffs_voucher_unique",
  "idx_invoice_payments_tx_inv_unique",
  "idx_invoice_payments_je_inv_unique",
  "idx_invoices_journal_entry_id_unique",
  "idx_supplier_invoice_payments_tx_inv_unique",
)


async def open_books(session: AsyncSession) -> "Books":
  """Books for one test; the unique indexes are gone only inside the test's transaction."""
  for name in CROSS_COMPANY_UNIQUE:
    table = await session.scalar(text("SELECT conrelid::regclass::text FROM pg_constraint WHERE conname = :n"), {"n": name})
    await session.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT {name}" if table else f"DROP INDEX {name}"))
  return Books(session)


class Books:
  """One company's rows. Every row `put` writes has a twin in another company pointing at the same records, so a read
  that forgot its company would answer with both."""

  def __init__(self, session: AsyncSession) -> None:
    self.session = session
    self.company = uuid4()
    self.other_company = uuid4()
    self._number = 0

  async def _insert(self, table: str, company: UUID, row_id: str, columns: dict[str, Any]) -> None:
    self._number += 1
    row: dict[str, Any] = {"id": row_id, "company_id": str(company), **REQUIRED.get(table, {})}
    if table not in NO_USER:
      row["user_id"] = str(uuid4())
    if table == "account_reconciliation_settlements":
      row["settled_by"] = str(uuid4())
    if table == "supplier_invoices":
      row |= {"arrival_number": self._number, "supplier_invoice_number": f"L-{self._number}"}
    if table == "invoices":
      row["invoice_number"] = f"F-{self._number}"
    row |= columns
    names = ", ".join(row)
    await self.session.execute(
      text(f"INSERT INTO {table} ({names}) SELECT {names} FROM jsonb_populate_record(NULL::{table}, CAST(:row AS jsonb))"), {"row": json.dumps(row)}
    )

  async def put(self, table: str, row_id: str | None = None, *, twin: bool = True, **columns: Any) -> str:
    row_id = row_id or str(uuid4())
    async with self.session.begin_nested():
      await self.session.execute(text("SET LOCAL session_replication_role = replica"))
      await self._insert(table, self.company, row_id, columns)
      if twin:
        await self._insert(table, self.other_company, str(uuid4()), columns)
      await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    return row_id
