"""Reading the Bankgirot split of a bank row (bank_transaction_parts) for the drawer and the batch allocation (port of
src/lib/transactions/parts-read.ts, ported early by banking.delta.06 for GET /transactions/{id}/parts).

Accounted reads the suggested invoices in slices of ID_READ_CHUNK because the ids travel in the gateway's query string;
one `= ANY(:ids)` read needs no slices.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.common.shared_types import BankTransactionPartSuggestionReason
from api.invoices.matchable_statuses import get_invoice_match_target_state, get_supplier_invoice_match_target_state


class TransactionPartSuggestedInvoice(TypedDict):
  kind: Literal["customer_invoice", "supplier_invoice"]
  # invoices.id or supplier_invoices.id, by `kind`.
  invoice_id: str
  invoice_number: str | None
  counterparty_name: str | None
  remaining_amount: float
  currency: str


class TransactionPartView(TypedDict):
  part_id: str
  seq: int
  amount: float
  currency: str
  counterparty_name: str | None
  counterparty_org_number: str | None
  counterparty_account: str | None
  reference: str | None
  invoice_numbers: list[str]
  message: str | None
  suggestion_reason: BankTransactionPartSuggestionReason | None
  # The open invoice ingest suggested; None when none, or when it is no longer open.
  suggested_invoice: TransactionPartSuggestedInvoice | None


def batch_allocations_from_parts(parts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]] | None:
  """The allocations a complete split asks for, ready for match_batch_allocate: one per part, each with its suggested
  invoice and the part's amount. None unless every part has a suggestion of one kind (an incomplete split is filled in
  by a person, part by part)."""
  if not parts:
    return None
  allocations: list[dict[str, Any]] = []
  for part in parts:
    amount = pg_value(abs(part["amount"]))
    if part["suggested_invoice_id"]:
      allocations.append({"kind": "customer_invoice", "invoice_id": part["suggested_invoice_id"], "amount": amount})
    elif part["suggested_supplier_invoice_id"]:
      allocations.append({"kind": "supplier_invoice", "supplier_invoice_id": part["suggested_supplier_invoice_id"], "amount": amount})
    else:
      return None
  return allocations if len({a["kind"] for a in allocations}) == 1 else None


async def _suggested_invoices(session: AsyncSession, company_id: UUID, parts: Sequence[Mapping[str, Any]]) -> dict[UUID, TransactionPartSuggestedInvoice]:
  invoices: dict[UUID, TransactionPartSuggestedInvoice] = {}
  invoice_ids = [p["suggested_invoice_id"] for p in parts if p["suggested_invoice_id"]]
  supplier_invoice_ids = [p["suggested_supplier_invoice_id"] for p in parts if p["suggested_supplier_invoice_id"]]
  if invoice_ids:
    rows = await session.execute(
      text("""
        SELECT i.id, i.invoice_number, i.remaining_amount, i.currency, i.status, c.name AS counterparty_name
        FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
        WHERE i.company_id = :c AND i.id = ANY(CAST(:ids AS uuid[]))
      """),
      {"c": company_id, "ids": invoice_ids},
    )
    for row in rows.mappings():
      if get_invoice_match_target_state(row) == "matchable":
        invoices[row["id"]] = _suggested("customer_invoice", row, row["invoice_number"])
  if supplier_invoice_ids:
    rows = await session.execute(
      text("""
        SELECT i.id, i.supplier_invoice_number, i.arrival_number, i.remaining_amount, i.currency, i.status, s.name AS counterparty_name
        FROM supplier_invoices i LEFT JOIN suppliers s ON s.id = i.supplier_id
        WHERE i.company_id = :c AND i.id = ANY(CAST(:ids AS uuid[]))
      """),
      {"c": company_id, "ids": supplier_invoice_ids},
    )
    for row in rows.mappings():
      if get_supplier_invoice_match_target_state(row) == "matchable":
        number = row["supplier_invoice_number"]
        if number is None and row["arrival_number"] is not None:
          number = f"LF-{row['arrival_number']}"
        invoices[row["id"]] = _suggested("supplier_invoice", row, number)
  return invoices


def _suggested(kind: Literal["customer_invoice", "supplier_invoice"], row: Mapping[str, Any], number: str | None) -> TransactionPartSuggestedInvoice:
  return {
    "kind": kind,
    "invoice_id": str(row["id"]),
    "invoice_number": number,
    "counterparty_name": row["counterparty_name"],
    "remaining_amount": pg_value(row["remaining_amount"]),
    "currency": row["currency"] if row["currency"] is not None else "SEK",
  }


async def read_transaction_parts(session: AsyncSession, company_id: UUID, transaction_id: UUID | str) -> list[TransactionPartView]:
  """The row's parts in the bank's order with their suggested invoices. Empty for a row without a split; a refused read
  raises."""
  rows = await session.execute(
    text("SELECT * FROM bank_transaction_parts WHERE company_id = :c AND transaction_id = CAST(:id AS uuid) ORDER BY seq"),
    {"c": company_id, "id": transaction_id},
  )
  parts = rows.mappings().all()
  if not parts:
    return []
  invoices = await _suggested_invoices(session, company_id, parts)

  views: list[TransactionPartView] = []
  for part in parts:
    suggested_id = part["suggested_invoice_id"] or part["suggested_supplier_invoice_id"]
    suggested = invoices.get(suggested_id) if suggested_id else None
    views.append(
      {
        "part_id": str(part["id"]),
        "seq": part["seq"],
        "amount": pg_value(part["amount"]),
        "currency": part["currency"],
        "counterparty_name": part["counterparty_name"],
        "counterparty_org_number": part["counterparty_org_number"],
        "counterparty_account": part["counterparty_account"],
        "reference": part["reference"],
        "invoice_numbers": part["invoice_numbers"] or [],
        "message": part["message"],
        "suggestion_reason": part["suggestion_reason"] if suggested else None,
        "suggested_invoice": suggested,
      }
    )
  return views
