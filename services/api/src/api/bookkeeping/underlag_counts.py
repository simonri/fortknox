"""The underlag the verifikat list shows per entry (port of src/lib/core/documents/underlag-counts.ts, bookkeeping.api.17,
ported early by bookkeeping.delta.04 for the journal list's include_counts).

`counts` counts BOTH direct attachments and documents retained on a supplier invoice that references the entry
(registration/payment FK or a supplier_invoice_payments row): BFL 5 kap 7 § accepts underlag via hänvisning. A
referenced doc counts only when ANCHORED to a journal entry (unanchored docs sit outside the WORM deletion guards).
Documents are deduplicated per entry. `invoice_references` counts the customer invoices that point at each entry
(#2298). `no_doc_required` holds the entries marked "Inget underlag krävs", with their reason.

Accounted read the ids in chunks of UNDERLAG_COUNTS_CHUNK for PostgREST's URL; here each read carries the chunk as one
array parameter, chunked the same so a read never grows past what the TS read.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_entry_references import get_invoice_references_for_journal_entries

UNDERLAG_COUNTS_CHUNK = 50


@dataclass(slots=True)
class UnderlagCounts:
  # Distinct underlag documents per journal entry id; entries with none are absent.
  counts: dict[str, int] = field(default_factory=dict)
  # Customer invoices referencing each journal entry id; entries with none are absent.
  invoice_references: dict[str, int] = field(default_factory=dict)
  # Entries marked "Inget underlag krävs", with the reason given; entries not marked are absent.
  no_doc_required: dict[str, str | None] = field(default_factory=dict)


async def count_underlag_for_journal_entries(session: AsyncSession, company_id: UUID | str, journal_entry_ids: Sequence[str]) -> UnderlagCounts:
  """countUnderlagForJournalEntries. The ids must already be validated UUIDs. Raises the first read error."""
  out = UnderlagCounts()
  for start in range(0, len(journal_entry_ids), UNDERLAG_COUNTS_CHUNK):
    r = await _count_chunk(session, str(company_id), list(journal_entry_ids[start : start + UNDERLAG_COUNTS_CHUNK]))
    out.counts.update(r.counts)
    out.invoice_references.update(r.invoice_references)
    out.no_doc_required.update(r.no_doc_required)
  return out


async def _count_chunk(session: AsyncSession, company_id: str, ids: list[str]) -> UnderlagCounts:
  values = {"c": company_id, "ids": ids}
  direct = await session.execute(
    text("""
      SELECT id, journal_entry_id FROM document_attachments
      WHERE company_id = :c AND is_current_version = true AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
    """),
    values,
  )
  si = await session.execute(
    text("""
      SELECT si.document_id, si.registration_journal_entry_id, si.payment_journal_entry_id, d.journal_entry_id AS anchored
      FROM supplier_invoices si
      LEFT JOIN document_attachments d ON d.id = si.document_id
      WHERE si.company_id = :c AND si.document_id IS NOT NULL
        AND (si.registration_journal_entry_id = ANY(CAST(:ids AS uuid[])) OR si.payment_journal_entry_id = ANY(CAST(:ids AS uuid[])))
    """),
    values,
  )
  sip = await session.execute(
    text("""
      SELECT p.journal_entry_id, si.document_id, d.journal_entry_id AS anchored
      FROM supplier_invoice_payments p
      LEFT JOIN supplier_invoices si ON si.id = p.supplier_invoice_id
      LEFT JOIN document_attachments d ON d.id = si.document_id
      WHERE p.company_id = :c AND p.journal_entry_id = ANY(CAST(:ids AS uuid[]))
    """),
    values,
  )
  exempt = await session.execute(
    text("SELECT journal_entry_id, reason FROM journal_entry_no_doc_required WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))"),
    values,
  )
  invoice_refs = await get_invoice_references_for_journal_entries(session, company_id, ids)

  # Distinct doc ids per entry: a supplier invoice's document referenced from both FK paths, or already directly
  # linked, must not double count.
  docs_by_entry: dict[str, set[str]] = {}

  def add(journal_entry_id: object, document_id: object) -> None:
    if not journal_entry_id or not document_id:
      return
    docs_by_entry.setdefault(str(journal_entry_id), set()).add(str(document_id))

  for row in direct.mappings():
    add(row["journal_entry_id"], row["id"])
  for row in si.mappings():
    if not row["anchored"]:
      continue  # unanchored: not underlag
    add(row["registration_journal_entry_id"], row["document_id"])
    add(row["payment_journal_entry_id"], row["document_id"])
  for row in sip.mappings():
    if not row["anchored"]:
      continue  # unanchored
    add(row["journal_entry_id"], row["document_id"])

  # Referenced entries outside the requested set (an SI FK can point at an entry the caller didn't ask about) must not
  # leak into the response.
  requested = set(ids)
  return UnderlagCounts(
    counts={entry: len(docs) for entry, docs in docs_by_entry.items() if entry in requested},
    invoice_references={entry: len(invoice_ids) for entry, invoice_ids in invoice_refs.items() if entry in requested},
    no_doc_required={str(row["journal_entry_id"]): row["reason"] for row in exempt.mappings() if str(row["journal_entry_id"]) in requested},
  )
