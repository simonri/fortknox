"""Editing the header of an unsettled supplier invoice (numbers, dates, reference, notes; never amounts or accounts):
port of src/lib/supplier-invoices/update-header.ts (ported early by purchasing.delta.02), shared by the dashboard PUT,
the v1 PATCH and the MCP tool.

The two fields a posted registration verifikat carries are refused once it is posted (#1230), an issued self-billing
invoice keeps its number and date (crm#1367), and the overdue label follows the new due date (#1206).
"""

from collections.abc import Callable, Mapping
from typing import Any

from api.accounts.ops import attempt, db_message
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.supplier_invoices.lifecycle import (
  find_changed_verifikat_fields,
  find_locked_verifikat_fields,
  is_unsettled_supplier_invoice_status,
  resolve_unsettled_status,
)
from api.supplier_invoices.rows import update_rows
from api.supplier_invoices.self_billing.edit_guard import self_billed_locked_fields


async def update_supplier_invoice_header(
  ctx: OperationContext,
  supplier_invoice_id: str,
  patch: Mapping[str, Any],
  *,
  dry_run: bool = False,
  columns: str = "*",
  door_gate: Callable[[Mapping[str, Any]], OperationOutcome | None] | None = None,
  keep_status: bool = False,
) -> OperationOutcome:
  """`patch` carries only the fields to change. `columns` is the projection read and answered (a door with a public
  contract passes its own; it must hold every column the rules read). `door_gate` is a door's own, narrower admission,
  asked of the stored row before the shared rules. `keep_status` leaves the stored label alone (the v1 PATCH's
  "registered in, registered out")."""
  if not patch:
    return OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"field": "body", "message": "At least one field must be supplied for update."})
  params = {"id": supplier_invoice_id, "c": str(ctx.company_id)}
  key = "id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)"
  found = await attempt(ctx.session, f"SELECT {columns} FROM supplier_invoices WHERE {key}", params)
  if found.error is not None:
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=found.error)
  if found.first is None:
    return OperationOutcome(ok=False, code="SI_NOT_FOUND")
  row = pg_row(found.first)

  refused = door_gate(row) if door_gate is not None else None
  if refused is not None:
    return refused
  # 'overdue' is editable: extending the due date is how an aged invoice gets back (#1206).
  if not is_unsettled_supplier_invoice_status(row["status"]):
    return OperationOutcome(ok=False, code="SI_EDIT_INVALID_STATUS", details={"currentStatus": row["status"]})
  if self_billed_fields := self_billed_locked_fields(patch, row):
    return OperationOutcome(ok=False, code="SI_SELF_BILL_IMMUTABLE", details={"fields": self_billed_fields})
  if locked_fields := find_locked_verifikat_fields(patch, row):
    return OperationOutcome(
      ok=False, code="SI_EDIT_VERIFIKAT_LOCKED", details={"fields": locked_fields, "journal_entry_id": row["registration_journal_entry_id"]}
    )

  resting_status = (
    row["status"] if keep_status else resolve_unsettled_status({**row, "due_date": patch.get("due_date") or row["due_date"]}, today_iso_stockholm())
  )
  rewrites_status = resting_status != row["status"]
  write = {**patch, "status": resting_status} if rewrites_status else dict(patch)
  if dry_run:
    changes = {field: {"from": row.get(field), "to": value} for field, value in patch.items() if row.get(field) != value}
    return OperationOutcome(ok=True, dry_run=True, preview={**row, **write, "changes": changes})

  # The write holds only while the invoice is still in the status just read.
  where = f"{key} AND status = :prev_status"
  params |= {"prev_status": row["status"]}
  if find_changed_verifikat_fields(patch, row):
    # A registration entry posted since the lock check must win the race.
    where += " AND registration_journal_entry_id IS NULL"
  if rewrites_status:
    # The new label is derived from the due date and the attest read above: pin them too.
    where += " AND due_date = CAST(CAST(:prev_due AS text) AS date) AND approved_at IS NOT DISTINCT FROM CAST(CAST(:prev_approved AS text) AS timestamptz)"
    params |= {"prev_due": row["due_date"], "prev_approved": row["approved_at"]}
  updated = await update_rows(ctx.session, "supplier_invoices", write, where, params, returning=columns)
  if updated.error is not None:
    ctx.log.error("supplier invoice header update failed", error=db_message(updated.error), supplierInvoiceId=supplier_invoice_id)
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=updated.error)
  if updated.first is not None:
    return OperationOutcome(ok=True, data=pg_row(updated.first))

  # No row matched: re-read, so the caller gets the reason that applies.
  current = await attempt(
    ctx.session,
    f"SELECT registration_journal_entry_id, invoice_date, supplier_invoice_number FROM supplier_invoices WHERE {key}",
    {"id": supplier_invoice_id, "c": str(ctx.company_id)},
  )
  now = pg_row(current.first) if current.first is not None else {}
  if now_locked := find_locked_verifikat_fields(patch, now):
    return OperationOutcome(
      ok=False,
      code="SI_EDIT_VERIFIKAT_LOCKED",
      details={"fields": now_locked, "journal_entry_id": now["registration_journal_entry_id"], "reason": "race"},
    )
  return OperationOutcome(ok=False, code="SI_EDIT_CONFLICT", details={"expectedStatus": row["status"], "expectedDueDate": row["due_date"], "reason": "race"})
