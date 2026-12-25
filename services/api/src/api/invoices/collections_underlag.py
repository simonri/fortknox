"""Port of src/lib/collections/underlag.ts (early, for invoicing.api.17): underlag for the collections vouchers. Link an archived
document to a voucher once, and copy a document onto another voucher (a document row links to one voucher, so the settlement PDF
reaches the C vouchers it settles as copies). Both are safe to run again after a crash.
"""

import hashlib
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service, storage_key
from api.bookkeeping.link_stamp import link_basis_columns
from api.invoices.collections_rows import read_row
from api.logging import Logger

_default_log = structlog.get_logger("collections/underlag")


async def link_document_once(session: AsyncSession, company_id: Any, document_id: str | None, journal_entry_id: str, log: Logger | None = None) -> bool:
  """Link an archived document to a voucher as its underlag, unless it already is. A document already on another voucher is left
  there (WORM: a link is never moved) and answers False."""
  if not document_id:
    return False
  row = await read_row(
    session,
    "SELECT journal_entry_id FROM document_attachments WHERE company_id = CAST(:c AS uuid) AND id = CAST(:d AS uuid)",
    c=str(company_id),
    d=document_id,
  )
  linked_to = row["journal_entry_id"] if row else None
  if linked_to == journal_entry_id:
    return True
  if linked_to:
    (log or _default_log).warning("document already sits on another voucher", documentId=document_id, journalEntryId=journal_entry_id)
    return False
  await document_service.link_to_journal_entry(session, company_id, document_id, journal_entry_id, link_basis_columns("system_derived"))
  return True


async def copy_document_to_voucher(session: AsyncSession, *, company_id: Any, user_id: Any, document_id: str, journal_entry_id: str, scope: str) -> str:
  """Archive a copy of an archived document, linked to another voucher; answers the copy's id. Idempotent: the id is deterministic
  for (company, `scope` and voucher, content), so a run that died after the copy finds it again instead of archiving a second one.
  The bytes are checked against the recorded hash."""
  row = await read_row(
    session,
    "SELECT storage_path, file_name, mime_type, sha256_hash FROM document_attachments WHERE company_id = CAST(:c AS uuid) AND id = CAST(:d AS uuid)",
    c=str(company_id),
    d=document_id,
  )
  if row is None:
    raise RuntimeError(f"document {document_id} not found")
  stored = await storage_key.download_document_object(row["storage_path"], str(company_id))
  if stored.data is None:
    raise RuntimeError(f"document {document_id} unreadable: {stored.error or 'no data'}")
  if hashlib.sha256(stored.data).hexdigest() != row["sha256_hash"]:
    raise RuntimeError(f"document {document_id} does not match its recorded hash")
  copy = await document_service.upload_document(
    session,
    user_id,
    company_id,
    {"name": row["file_name"], "buffer": stored.data, "type": row["mime_type"] if row["mime_type"] is not None else "application/pdf"},
    {
      "upload_source": "system",
      "journal_entry_id": journal_entry_id,
      "linkBasis": link_basis_columns("system_derived"),
      "idempotency_key": f"{scope}:{journal_entry_id}",
      "extractionOwner": "none",
    },
  )
  return str(copy["id"])
