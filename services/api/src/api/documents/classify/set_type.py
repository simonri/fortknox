"""A person sets a document's type (port of src/lib/documents/classify/set-type.ts, ported early by documents.delta.01).

Dokument's "Ändra typ" (POST /documents/{id}/classification), an approved gnubok_set_document_type, and the doc_type
an MCP upload names. The type becomes the current classification and the model never overrides it. An admitted
document stays admitted; a held one is admitted by this answer too (naming the type is saying it belongs here). The
type decides the schema, so the extraction is queued again where the Arkiv brain runs; what the old type derived (an
agreement, its obligations, deadlines and facts) is withdrawn unless the new type is the same kind of agreement.

Only a document of `company_id` is typed: the company filter is the tenancy check.
"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import service as arkiv
from api.documents import repository, service
from api.documents.classify.classify import record_human_classification
from api.documents.classify.taxonomy import DocType
from api.documents.locked_period import fill_type_from_classification


@dataclass(frozen=True, slots=True)
class SetDocumentTypeOutcome:
  status: Literal["set", "not_found", "error"]
  document_id: str | None = None
  doc_type: DocType | None = None
  previous_doc_type: str | None = None
  withdrawn_agreement_id: str | None = None
  reason: str | None = None


async def set_document_type_by_person(
  session: AsyncSession, *, company_id: UUID | str, document_id: str, user_id: UUID | str, doc_type: DocType
) -> SetDocumentTypeOutcome:
  fetched = await repository.fetch(
    session,
    """
      SELECT id, doc_type, journal_entry_id, journal_entry_line_id FROM document_attachments
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """,
    {"id": document_id, "c": company_id},
  )
  if fetched.error is not None:
    return SetDocumentTypeOutcome(status="error", reason=f"document fetch failed: {fetched.error.get('message')}")
  doc = fetched.first
  if doc is None:
    return SetDocumentTypeOutcome(status="not_found")
  # The type it showed: a booked document typed after its period closed keeps it on the classification. Best effort,
  # as it only reports what was there.
  [shown] = await fill_type_from_classification(session, [dict(doc)])
  previous_doc_type = shown.get("doc_type")

  # Withdraw first, save the type after: a failed withdrawal leaves the old type in place with nothing
  # half-corrected, and the withdrawal is idempotent, so a retry finishes the job.
  withdrawn = await arkiv.withdraw_derived_agreement(session, document_id, doc_type, f"Dokumentet är {doc_type}, inte ett avtal (rättat av en person)")
  if withdrawn.status == "error":
    return SetDocumentTypeOutcome(status="error", reason=withdrawn.reason)
  out = await record_human_classification(session, document_id, user_id, doc_type=doc_type, relevance="relevant")
  if out.status != "classified":
    return SetDocumentTypeOutcome(status="error", reason=out.reason if out.reason is not None else "Kunde inte spara.")
  # The brain reads the record out of the retyped document; the shelf keeps the type and the pages.
  if arkiv.is_arkiv_brain_enabled(company_id):
    await service.enqueue_document_job(session, company_id, document_id, "extract")
  return SetDocumentTypeOutcome(
    status="set",
    document_id=document_id,
    doc_type=doc_type,
    previous_doc_type=previous_doc_type,
    withdrawn_agreement_id=withdrawn.agreement_id if withdrawn.status == "withdrawn" else None,
  )
