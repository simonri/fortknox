"""Supplier (leverantör) archive: the one write path behind the v1 DELETE /suppliers/{id} and the MCP
gnubok_archive_supplier, operation suppliers.archive (port of src/lib/suppliers/archive-supplier.ts, crm#1796).

Archiving is a soft delete: archived_at is set and the row stays, with its supplier invoices and history. Un-archive
with update_supplier (archived_at None).
"""

from datetime import UTC, datetime

from api.accounts.ops import attempt, failure
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.invariants.uuid import UUID_PATTERN
from api.parties.rows import json_rows, update_returning
from api.suppliers.record import SUPPLIER_RECORD_KEYS, read_supplier_record

# A supplier with an invoice in one of these states is not archived: the supplier record is where the seller's name and
# address live for an invoice still to be paid, credited or settled. `disputed` is included so a held supplier invoice
# still blocks archive: the seller record may still be needed if the dispute resolves into a kreditfaktura or partial
# payment.
OPEN_SUPPLIER_INVOICE_STATUSES = ("registered", "approved", "partially_paid", "overdue", "disputed")


async def archive_supplier(ctx: OperationContext, supplier_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Archive one supplier. Refused with SUPPLIER_HAS_INVOICES while it has an open supplier invoice
  (details.open_invoice_count). The dry run answers the record as it would read archived and writes nothing. Archiving
  an archived supplier goes through again."""
  # A non-uuid id can never match a row: 404, not a uuid cast error.
  if UUID_PATTERN.search(supplier_id) is None:
    return failure("SUPPLIER_NOT_FOUND")

  open_invoices = await attempt(
    ctx.session,
    """
      SELECT count(*) AS count FROM supplier_invoices
      WHERE company_id = :c AND supplier_id = CAST(CAST(:s AS text) AS uuid) AND status = ANY(:statuses)
    """,
    {"c": ctx.company_id, "s": supplier_id, "statuses": list(OPEN_SUPPLIER_INVOICE_STATUSES)},
  )
  if open_invoices.error is not None:
    return failure("SUPPLIER_UPDATE_FAILED", error=open_invoices.error)
  open_invoice_count = json_rows(open_invoices)[0]["count"]
  if open_invoice_count > 0:
    return failure("SUPPLIER_HAS_INVOICES", details={"open_invoice_count": open_invoice_count})

  archived_at = datetime.now(UTC)

  if dry_run:
    current, error = await read_supplier_record(ctx.session, ctx.company_id, supplier_id)
    if error is not None:
      return failure("SUPPLIER_UPDATE_FAILED", error=error)
    if current is None:
      return failure("SUPPLIER_NOT_FOUND")
    iso = archived_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return OperationOutcome(ok=True, dry_run=True, preview={**current, "supplier_id": supplier_id, "archived_at": iso})

  # is_active is the legacy flag the dashboard filters still read: it follows every archive and un-archive.
  updated = await update_returning(
    ctx.session, "suppliers", {"archived_at": archived_at, "is_active": False}, {"company_id": ctx.company_id, "id": supplier_id}
  )
  if updated.error is not None:
    ctx.log.error("supplier archive failed", error=str(updated.error))
    return failure("SUPPLIER_UPDATE_FAILED", error=updated.error)
  if not updated.rows:
    return failure("SUPPLIER_NOT_FOUND")
  row = json_rows(updated)[0]
  return OperationOutcome(ok=True, data={key: row[key] for key in SUPPLIER_RECORD_KEYS})
