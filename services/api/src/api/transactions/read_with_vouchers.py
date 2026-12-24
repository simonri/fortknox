"""One bank transaction with everything that books it and every document behind it, for a reader that holds only the
transaction id (MCP gnubok_get_transaction; port of src/lib/transactions/read-with-vouchers.ts).

A row is booked through any of three anchors (is_booked): its own pointer, a transaction_voucher_links row (a bulk-booked
samlingsverifikat, a split, a residual) or an invoice or supplier invoice payment of a batch allocation. Reading only the
pointer would show those rows as unbooked.

Every query filters by company_id. A failed read raises: an unread anchor must never answer "not booked".
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import db_error
from api.transactions.detail_columns import TRANSACTION_DETAIL_COLUMNS

_LIMIT = 50
"""Verifikat and documents per transaction at most: a row is booked by one, rarely a handful."""

_DOCUMENT_COLUMNS = "id, file_name, mime_type, doc_type, page_count, journal_entry_id"


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  """Rows as JSON carried them, the numerics kept as Decimal."""
  try:
    async with session.begin_nested():
      found = (await session.execute(text(sql), params)).mappings().all()
  except DBAPIError as e:
    raise db_error(e, None) from e
  return [{key: value if isinstance(value, Decimal) else pg_value(value) for key, value in row.items()} for row in found]


async def read_transaction_with_vouchers(session: AsyncSession, company_id: UUID | str, transaction_id: UUID | str) -> dict[str, Any] | None:
  """readTransactionWithVouchers: None when the company has no such row. The TS's TransactionWithVouchers: every column of
  TRANSACTION_DETAIL_COLUMNS, `id` read as `transaction_id` and the default category 'uncategorized' as None (the verifikat
  is the booking truth), plus

  - `is_ignored`, `booked` (a live verifikat books the row, public.bank_row_anchors)
  - `verifikat`: journal_entry_id, voucher, entry_date, status, description, source_type, `anchored_by` (how the row points
    at it: pointer, bank_line, clearing, other, invoice_payment, supplier_invoice_payment) and `lines`
  - `documents`: document_id, file_name, mime_type, doc_type, page_count, journal_entry_id (the verifikat it is underlag
    for; None for a pin only) and `pinned_to_transaction` (the row's own document_id)."""
  scope = {"c": str(company_id), "t": str(transaction_id), "limit": _LIMIT}
  found = await _rows(
    session,
    f"""
      SELECT {TRANSACTION_DETAIL_COLUMNS}, is_ignored, public.is_transaction_booked(id) AS is_booked
        FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = CAST(:t AS uuid)
    """,
    {"c": scope["c"], "t": scope["t"]},
  )
  if not found:
    return None
  tx = found[0]

  anchors: dict[str, list[str]] = {}

  def anchor(journal_entry_id: str | None, by: str) -> None:
    if journal_entry_id:
      ways = anchors.setdefault(journal_entry_id, [])
      if by not in ways:
        ways.append(by)

  def anchored(columns: str, table: str) -> str:
    return f"SELECT {columns} FROM {table} WHERE company_id = CAST(:c AS uuid) AND transaction_id = CAST(:t AS uuid) LIMIT :limit"

  anchor(tx["journal_entry_id"], "pointer")
  for link in await _rows(session, anchored("journal_entry_id, role", "transaction_voucher_links"), scope):
    anchor(link["journal_entry_id"], link["role"] if link["role"] in ("bank_line", "clearing", "other") else "bank_line")
  for payment in await _rows(session, anchored("journal_entry_id", "invoice_payments"), scope):
    anchor(payment["journal_entry_id"], "invoice_payment")
  for payment in await _rows(session, anchored("journal_entry_id", "supplier_invoice_payments"), scope):
    anchor(payment["journal_entry_id"], "supplier_invoice_payment")

  verifikat: list[dict[str, Any]] = []
  documents: dict[str, dict[str, Any]] = {}

  def document(row: Mapping[str, Any]) -> None:
    documents.setdefault(
      row["id"],
      {
        "document_id": row["id"],
        **{key: row[key] for key in ("file_name", "mime_type", "doc_type", "page_count", "journal_entry_id")},
        "pinned_to_transaction": row["id"] == tx["document_id"],
      },
    )

  if tx["document_id"]:
    for row in await _rows(
      session,
      f"SELECT {_DOCUMENT_COLUMNS} FROM document_attachments WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      {"c": scope["c"], "id": tx["document_id"]},
    ):
      document(row)

  if anchors:
    of_entries = {"c": scope["c"], "ids": list(anchors), "limit": _LIMIT}
    entries = await _rows(
      session,
      """
        SELECT id, voucher_series, voucher_number, entry_date, status, description, source_type
          FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) LIMIT :limit
      """,
      of_entries,
    )
    lines: dict[str, list[dict[str, Any]]] = {}
    for line in await _rows(
      session,
      """
        SELECT journal_entry_id, account_number, debit_amount, credit_amount, line_description
          FROM journal_entry_lines WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY coalesce(sort_order, 0)
      """,
      {"ids": [entry["id"] for entry in entries]},
    ):
      lines.setdefault(line.pop("journal_entry_id"), []).append(
        {**line, "debit_amount": line["debit_amount"] or Decimal(0), "credit_amount": line["credit_amount"] or Decimal(0)}
      )
    order = list(anchors)
    for entry in sorted(entries, key=lambda e: order.index(e["id"])):
      verifikat.append(
        {
          "journal_entry_id": entry["id"],
          "voucher": format_voucher(entry),
          **{key: entry[key] for key in ("entry_date", "status", "description", "source_type")},
          "anchored_by": anchors[entry["id"]],
          "lines": lines.get(entry["id"], []),
        }
      )
    for row in await _rows(
      session,
      f"""
        SELECT {_DOCUMENT_COLUMNS} FROM document_attachments
         WHERE company_id = CAST(:c AS uuid) AND is_current_version = true AND journal_entry_id = ANY(CAST(:ids AS uuid[])) LIMIT :limit
      """,
      of_entries,
    ):
      document(row)

  fields = {key: value for key, value in tx.items() if key not in ("id", "is_ignored", "is_booked")}
  return {
    "transaction_id": tx["id"],
    **fields,
    "category": None if tx["category"] == "uncategorized" else tx["category"],
    "is_ignored": tx["is_ignored"] is True,
    "booked": tx["is_booked"] is True,
    "verifikat": verifikat,
    "documents": list(documents.values()),
  }
