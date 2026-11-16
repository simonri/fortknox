"""Followable references from a verifikation back to its underlag (port of
src/lib/core/bookkeeping/journal-entry-references.ts, in part: getJournalEntryUnderlagReferences and
getInvoiceReferencesForJournalEntries, ported early by bookkeeping.api.02 for GET .../references and the
missing-underlag resolution; getInvoicesExplainingJournalEntries stays with bookkeeping.api.10).

A reference is the customer or supplier invoice that identifies what the affärshändelse avser and who the motpart
is, or the lönekörning that computed it: the verifieringskedja is followable from the verifikat side too (BFL 5 kap
7 §, BFNAR 2013:2). Bank transactions are deliberately not underlag: a bank line is the trace of the affärshändelse,
not its underlag.

Every query is company-scoped, so an id outside the company resolves to no references.
"""

from collections.abc import Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.service import NON_ISSUED_INVOICE_STATUSES

type UnderlagReferenceType = Literal["invoice", "supplier_invoice", "salary_run"]


class UnderlagReference(TypedDict, total=False):
  type: UnderlagReferenceType
  id: str
  number: str
  document_id: str


# The source_type every entry createSalaryRunEntries() posts carries, with source_id = the salary_runs row.
SALARY_RUN_ENTRY_TYPE = "salary_payment"

_NOT_ISSUED = "status NOT IN (" + ", ".join(f"'{s}'" for s in NON_ISSUED_INVOICE_STATUSES) + ")"

# The supplier-invoice columns, with the anchor check: a supplier invoice's document only counts as this
# verifikation's underlag when it is anchored to a journal entry (only anchored docs sit behind the WORM deletion
# guards, and every missing-underlag surface requires one).
_SUPPLIER_INVOICE_SELECT = """
  SELECT si.id, si.supplier_invoice_number, CASE WHEN da.journal_entry_id IS NOT NULL THEN si.document_id END AS anchored_document_id
    FROM supplier_invoices si LEFT JOIN document_attachments da ON da.id = si.document_id
   WHERE si.company_id = :c AND {where}
   ORDER BY si.id
"""


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
  return list((await session.execute(text(sql), params)).mappings())


async def get_journal_entry_underlag_references(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> list[UnderlagReference]:
  """Every customer/supplier invoice linked to a verifikation, across the FK paths the engine books through
  (invoices.journal_entry_id, invoice_payments.journal_entry_id, supplier_invoices.registration_/payment_
  journal_entry_id, supplier_invoice_payments.journal_entry_id), plus the lönekörning that posted it. Deduplicated by
  id: an invoice reachable via several paths appears once."""
  c = str(company_id)
  je = journal_entry_id

  invoices: dict[str, str] = {}
  # Direct link; issued invoices only (a draft or cancelled invoice is no underlag).
  for inv in await _rows(
    session, f"SELECT id, invoice_number FROM invoices WHERE company_id = :c AND journal_entry_id = :je AND {_NOT_ISSUED} ORDER BY id", {"c": c, "je": je}
  ):
    invoices[str(inv["id"])] = inv["invoice_number"]

  payment_invoice_ids: dict[str, None] = {}
  for row in await _rows(session, "SELECT id, invoice_id FROM invoice_payments WHERE journal_entry_id = :je ORDER BY id", {"je": je}):
    if row["invoice_id"] and str(row["invoice_id"]) not in invoices:
      payment_invoice_ids[str(row["invoice_id"])] = None
  if payment_invoice_ids:
    for inv in await _rows(
      session,
      f"SELECT id, invoice_number FROM invoices WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) AND {_NOT_ISSUED} ORDER BY id",
      {"c": c, "ids": list(payment_invoice_ids)},
    ):
      invoices[str(inv["id"])] = inv["invoice_number"]

  supplier_invoices: dict[str, tuple[str, str | None]] = {}

  def keep(si: Any) -> None:
    doc = si["anchored_document_id"]
    supplier_invoices[str(si["id"])] = (si["supplier_invoice_number"], str(doc) if doc else None)

  for column in ("registration_journal_entry_id", "payment_journal_entry_id"):
    for si in await _rows(session, _SUPPLIER_INVOICE_SELECT.format(where=f"si.{column} = :je"), {"c": c, "je": je}):
      keep(si)

  supplier_payment_ids: dict[str, None] = {}
  for row in await _rows(session, "SELECT id, supplier_invoice_id FROM supplier_invoice_payments WHERE journal_entry_id = :je ORDER BY id", {"je": je}):
    if row["supplier_invoice_id"] and str(row["supplier_invoice_id"]) not in supplier_invoices:
      supplier_payment_ids[str(row["supplier_invoice_id"])] = None
  if supplier_payment_ids:
    for si in await _rows(session, _SUPPLIER_INVOICE_SELECT.format(where="si.id = ANY(CAST(:ids AS uuid[]))"), {"c": c, "ids": list(supplier_payment_ids)}):
      keep(si)

  # The lönekörning: the entry's own source columns, then the run they name (company-scoped, so a deleted or foreign
  # run yields no reference rather than a dead link).
  salary_run: UnderlagReference | None = None
  entry_rows = await _rows(session, "SELECT source_type, source_id FROM journal_entries WHERE company_id = :c AND id = :je", {"c": c, "je": je})
  entry = entry_rows[0] if len(entry_rows) == 1 else None
  if entry is not None and entry["source_type"] == SALARY_RUN_ENTRY_TYPE and entry["source_id"]:
    runs = await _rows(session, "SELECT id, period_year, period_month FROM salary_runs WHERE company_id = :c AND id = :id", {"c": c, "id": entry["source_id"]})
    if len(runs) == 1:
      run = runs[0]
      salary_run = {"type": "salary_run", "id": str(run["id"]), "number": f"{run['period_year']}-{run['period_month']:02d}"}

  references: list[UnderlagReference] = [{"type": "invoice", "id": i, "number": n} for i, n in invoices.items()]
  for si_id, (number, document_id) in supplier_invoices.items():
    ref: UnderlagReference = {"type": "supplier_invoice", "id": si_id, "number": number}
    if document_id:
      ref["document_id"] = document_id
    references.append(ref)
  if salary_run is not None:
    references.append(salary_run)
  return references


async def get_invoice_references_for_journal_entries(session: AsyncSession, company_id: UUID | str, journal_entry_ids: Sequence[str]) -> dict[str, list[str]]:
  """Which issued register invoices point at each of the given journal entries (invoices.journal_entry_id, then
  invoice_payments.journal_entry_id): invoice ids per journal entry id, direct link first, then payment rows in id
  order, deduplicated. An entry present here is backed by that invoice (BFL 5 kap 7 §, the customer arm of the
  verifikat_without_documents predicate)."""
  result: dict[str, list[str]] = {}
  if not journal_entry_ids:
    return result
  params = {"c": str(company_id), "ids": list(journal_entry_ids)}

  def add(journal_entry_id: Any, invoice_id: Any) -> None:
    if not journal_entry_id or not invoice_id:
      return
    bucket = result.setdefault(str(journal_entry_id), [])
    if str(invoice_id) not in bucket:
      bucket.append(str(invoice_id))

  for row in await _rows(
    session,
    f"SELECT id, journal_entry_id FROM invoices WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[])) AND {_NOT_ISSUED} ORDER BY id",
    params,
  ):
    add(row["journal_entry_id"], row["id"])
  for row in await _rows(
    session,
    f"""
      SELECT p.id, p.invoice_id, p.journal_entry_id FROM invoice_payments p JOIN invoices i ON i.id = p.invoice_id
       WHERE p.company_id = :c AND p.journal_entry_id = ANY(CAST(:ids AS uuid[])) AND i.{_NOT_ISSUED}
       ORDER BY p.id
    """,
    params,
  ):
    add(row["journal_entry_id"], row["invoice_id"])
  return result
