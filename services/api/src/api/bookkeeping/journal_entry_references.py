"""Followable references from a verifikation back to its underlag (port of
src/lib/core/bookkeeping/journal-entry-references.ts, whole: getJournalEntryUnderlagReferences and
getInvoiceReferencesForJournalEntries ported early by bookkeeping.api.02 for GET .../references and the
missing-underlag resolution; getInvoicesExplainingJournalEntries, INVOICE_SOURCED_ENTRY_TYPES and LINK_LOOKUP_CHUNK by
bookkeeping.api.10).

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

from api.auth.read_in_slices import ID_READ_CHUNK
from api.bookkeeping.correction_chain import MAX_CHAIN_WALK
from api.invoices.service import NON_ISSUED_INVOICE_STATUSES

type UnderlagReferenceType = Literal["invoice", "supplier_invoice", "salary_run"]


class UnderlagReference(TypedDict, total=False):
  type: UnderlagReferenceType
  id: str
  # NULL for a supplier invoice without the supplier's number.
  number: str | None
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

  supplier_invoices: dict[str, tuple[str | None, str | None]] = {}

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


# Source types the invoice engine writes with source_id = the id of the register invoice (an `invoices` row; credit
# notes are rows there too) that the entry books. For these the entry's own source columns are the link.
# `rot_rut_payout` is deliberately absent: its source_id is the ROT/RUT request, not an invoice.
INVOICE_SOURCED_ENTRY_TYPES: frozenset[str] = frozenset({"invoice_created", "invoice_paid", "invoice_cash_payment", "credit_note", "reminder_fee"})

# Ids per lookup: Accounted's one slice size, kept so the batching is the same.
LINK_LOOKUP_CHUNK = ID_READ_CHUNK


class ExplainableJournalEntry(TypedDict, total=False):
  """The columns get_invoices_explaining_journal_entries reads off an entry."""

  id: str
  source_type: str | None
  source_id: str | None
  # Storno: the entry this one cancels (reverse_entry / correct_entry).
  reverses_id: str | None
  # Rättelse: the entry this one replaces (correct_entry).
  correction_of_id: str | None


def _chunks(ids: list[str], size: int) -> list[list[str]]:
  return [ids[i : i + size] for i in range(0, len(ids), size)]


async def fetch_chain_parents(session: AsyncSession, company_id: UUID | str, ids: list[str]) -> list[ExplainableJournalEntry]:
  """The parent rows the chain walk reads, by id, company-scoped."""
  rows = await _rows(
    session,
    """
      SELECT id::text, source_type, source_id::text, reverses_id::text, correction_of_id::text FROM journal_entries
       WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))
       ORDER BY id
    """,
    {"c": str(company_id), "ids": ids},
  )
  return [
    {"id": r["id"], "source_type": r["source_type"], "source_id": r["source_id"], "reverses_id": r["reverses_id"], "correction_of_id": r["correction_of_id"]}
    for r in rows
  ]


async def get_invoices_explaining_journal_entries(
  session: AsyncSession, company_id: UUID | str, entries: Sequence[ExplainableJournalEntry]
) -> dict[str, list[str]]:
  """Which register invoices explain each of the given journal entries, through every link the register keeps:

  1. the engine's own entries: source_id IS the invoice id (INVOICE_SOURCED_ENTRY_TYPES);
  2. the invoice side: invoices.journal_entry_id and invoice_payments.journal_entry_id
     (get_invoice_references_for_journal_entries);
  3. the rättelse chain: a storno or correction carries reverses_id / correction_of_id and is explained by whatever
     explains the entry it cancels or replaces, walked upwards until an attribution is found, under the same
     MAX_CHAIN_WALK cap correction_chain_depth applies (reverse_entry copies the original's polymorphic source_id,
     correct_entry copies nothing, and the register never points at a storno).

  Values are invoice ids per entry id; an entry is present only when at least one invoice explains it. An engine
  entry is attributed by its source_id whether or not that invoice still exists (a missing one is a data defect for
  the caller to report), and a chain entry inherits its root's attribution the same way. An explicit link on the
  entry itself wins over an inherited one. Parents are fetched by id, company scoped and chunked, so the storno of a
  May invoice booked in June is resolved from June's entries alone (#2351)."""
  result: dict[str, list[str]] = {}
  if not entries:
    return result

  # Chain entries waiting for their parent's attribution, by parent id.
  waiting_on: dict[str, list[str]] = {}
  # Links between an attributed entry and the root that explains it (0 for its own source_id or invoice-side link).
  depth_of: dict[str, int] = {}
  # Every id considered so far (the batch plus fetched parents): a cycle or a shared parent is never fetched twice.
  seen: set[str] = {e["id"] for e in entries}

  def assign(entry_id: str, invoice_ids: list[str], depth: int) -> None:
    """Attribute an entry and every descendant waiting on it. Iterative, with the depth carried: a descendant more
    than MAX_CHAIN_WALK links below the root resolves to no invoice, the cap the fetched walk applies."""
    queue: list[tuple[str, int]] = [(entry_id, depth)]
    i = 0
    while i < len(queue):
      current, d = queue[i]
      if current not in result:
        result[current] = invoice_ids if i == 0 else list(invoice_ids)
        depth_of[current] = d
        if d < MAX_CHAIN_WALK:
          queue.extend((child, d + 1) for child in waiting_on.get(current, []))
      i += 1

  frontier: list[ExplainableJournalEntry] = list(entries)
  hop = 0
  while frontier:
    unresolved: list[ExplainableJournalEntry] = []
    for entry in frontier:
      source_id = entry.get("source_id")
      if source_id and (entry.get("source_type") or "") in INVOICE_SOURCED_ENTRY_TYPES:
        assign(entry["id"], [source_id], 0)
      else:
        unresolved.append(entry)

    for ids in _chunks([e["id"] for e in unresolved], LINK_LOOKUP_CHUNK):
      refs = await get_invoice_references_for_journal_entries(session, company_id, ids)
      for entry_id, invoice_ids in refs.items():
        assign(entry_id, invoice_ids, 0)

    parent_ids: list[str] = []
    for entry in unresolved:
      if entry["id"] in result:
        continue
      parent_id = entry.get("correction_of_id") or entry.get("reverses_id") or None
      if not parent_id:
        continue
      inherited = result.get(parent_id)
      if inherited is not None:
        depth = depth_of.get(parent_id, 0) + 1
        if depth <= MAX_CHAIN_WALK:
          assign(entry["id"], list(inherited), depth)
        continue
      waiting_on.setdefault(parent_id, []).append(entry["id"])
      if parent_id not in seen:
        seen.add(parent_id)
        parent_ids.append(parent_id)
    if not parent_ids or hop >= MAX_CHAIN_WALK:
      break

    frontier = []
    for ids in _chunks(parent_ids, LINK_LOOKUP_CHUNK):
      frontier.extend(await fetch_chain_parents(session, company_id, ids))
    hop += 1

  return result
