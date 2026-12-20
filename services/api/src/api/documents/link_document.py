"""Linking an uploaded document (underlag) to a verifikat (port of src/lib/documents/link-document.ts, ported early by
documents.delta.01 for POST /documents/{id}/link).

The one rule set behind every door that links from a request, so the doors cannot drift:

  - the document and the verifikat belong to the company, and a line, when given, belongs to that verifikat (the FK
    checks existence only, and a wrong pin is permanent once set);
  - a set link never changes, whatever the holder's status (enforce_document_journal_entry_immutability; BFL 5 kap
    6-7 §§, 7 kap); re-linking to the same verifikat is a no-op or a line-level refinement and allowed;
  - a verifikat in a closed or locked period takes no underlag (enforce_period_lock_documents);
  - after the link, every inbox item that carries the document and is not yet handled is stamped with the verifikat.
    An inbox_item_id the caller sends no longer decides which item is stamped;
  - one underlag on several verifikat is a byte-identical copy per verifikat, never a second link of the same row:
    with `copy` a document another verifikat holds is copied onto this one instead of refused.

The triggers stay authoritative: a write that races past these checks is still refused there, and
link_to_journal_entry raises it, which each door maps as before.
"""

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.document_content import compute_sha256
from api.common.db_error import db_error
from api.documents import repository
from api.documents.locked_period import fill_type_from_classification
from api.documents.underlag_import import is_period_locked
from api.transactions import service as transactions


@dataclass(frozen=True, slots=True)
class LinkDocumentInput:
  document_id: str
  journal_entry_id: str
  journal_entry_line_id: str | None = None
  # The inbox item the caller says the document came from: it only makes a link that stamped nothing worth a log line.
  inbox_item_id: str | None = None
  # When another verifikat holds the document, link a byte-identical copy to this one instead of refusing.
  copy: bool = False


@dataclass(frozen=True, slots=True)
class LinkDocumentTarget:
  document: dict[str, Any]
  entry: dict[str, Any]


@dataclass(frozen=True, slots=True)
class LinkDocumentRefusal:
  code: Literal["NOT_FOUND", "DOC_LINK_ALREADY_LINKED", "PERIOD_LOCKED"]
  details: dict[str, Any]
  ok: Literal[False] = False


@dataclass(frozen=True, slots=True)
class LinkDocumentResult:
  target: LinkDocumentTarget
  dry_run: bool
  # The row now on the verifikat (the document itself, or its copy); None on a dry run.
  document: dict[str, Any] | None = None
  # The document the row is a copy of; None when the document itself is linked.
  copy_of_document_id: str | None = None
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class LinkDocumentCopyResult:
  document: dict[str, Any]
  source_document_id: str
  target: LinkDocumentTarget
  # True when the verifikat already held these exact bytes: nothing was written.
  reused: bool
  ok: Literal[True] = True


@dataclass(slots=True)
class _Lookup:
  row: dict[str, Any] | None
  error: dict[str, Any] | None = field(default=None)


def _is_lookup_miss(error: dict[str, Any] | None) -> bool:
  """A lookup by id that failed only because no row can match: the id is not a UUID (22P02). Any other database
  failure is raised with its SQLSTATE, so a timeout never reads as a wrong id."""
  return error is None or error.get("code") in ("PGRST116", "22P02")


async def _lookup(session: AsyncSession, sql: str, params: dict[str, Any]) -> _Lookup:
  fetched = await repository.fetch(session, sql, params)
  return _Lookup(fetched.first, fetched.error)


async def check_document_link(
  session: AsyncSession, company_id: UUID | str, input_: LinkDocumentInput, *, as_copy: bool = False
) -> LinkDocumentTarget | LinkDocumentRefusal:
  """Every rule a link must pass, without writing anything. Raises on a database failure. `as_copy`: the link will
  carry a copy of the document (a new row), so where the source document is held does not matter."""
  params = {"c": company_id}
  doc_res = await _lookup(
    session,
    """
      SELECT id, file_name, mime_type, doc_type, journal_entry_id, journal_entry_line_id FROM document_attachments
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """,
    {**params, "id": input_.document_id},
  )
  entry_res = await _lookup(
    session,
    """
      SELECT id, entry_date, description, voucher_series, voucher_number, status, fiscal_period_id FROM journal_entries
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """,
    {**params, "id": input_.journal_entry_id},
  )
  if not _is_lookup_miss(doc_res.error):
    raise db_error(doc_res.error, "document link: document lookup failed")
  if not _is_lookup_miss(entry_res.error):
    raise db_error(entry_res.error, "document link: journal entry lookup failed")
  document = None if doc_res.error else doc_res.row
  entry = None if entry_res.error else entry_res.row
  if document is None:
    return LinkDocumentRefusal(code="NOT_FOUND", details={"resource": "document"})
  if entry is None:
    return LinkDocumentRefusal(code="NOT_FOUND", details={"resource": "journal_entry", "field": "journal_entry_id"})

  line_id = input_.journal_entry_line_id or None
  if line_id:
    # The verifikat is company-checked above, so a line on it is the company's.
    line_res = await _lookup(
      session,
      "SELECT id FROM journal_entry_lines WHERE id = CAST(CAST(:id AS text) AS uuid) AND journal_entry_id = :je",
      {"id": line_id, "je": entry["id"]},
    )
    if not _is_lookup_miss(line_res.error):
      raise db_error(line_res.error, "document link: journal entry line lookup failed")
    if line_res.error or line_res.row is None:
      return LinkDocumentRefusal(code="NOT_FOUND", details={"resource": "journal_entry_line", "field": "journal_entry_line_id"})

  held_by = str(document["journal_entry_id"]) if document["journal_entry_id"] is not None else None
  entry_id = str(entry["id"])
  held_elsewhere = held_by is not None and held_by != entry_id
  current_line = str(document["journal_entry_line_id"]) if document["journal_entry_line_id"] is not None else None
  line_change = held_by == entry_id and current_line is not None and current_line != line_id
  if not as_copy and (held_elsewhere or line_change):
    # Read only to name the holder: the refusal does not depend on it.
    holder_res = await _lookup(
      session,
      "SELECT status, voucher_series, voucher_number FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
      {**params, "id": held_by},
    )
    if not _is_lookup_miss(holder_res.error):
      raise db_error(holder_res.error, "document link: holder lookup failed")
    holder = {"journal_entry_id": held_by, **holder_res.row} if holder_res.row is not None else None
    return LinkDocumentRefusal(code="DOC_LINK_ALREADY_LINKED", details={"holder": holder, "current_journal_entry_id": held_by, "line_change": line_change})

  if entry["fiscal_period_id"]:
    period_res = await _lookup(
      session,
      """
        SELECT id, period_start, is_closed, locked_at, closed_externally, closing_entry_id FROM fiscal_periods
        WHERE id = :id AND company_id = :c
      """,
      {**params, "id": entry["fiscal_period_id"]},
    )
    if not _is_lookup_miss(period_res.error):
      raise db_error(period_res.error, "document link: fiscal period lookup failed")
    period = None if period_res.error else period_res.row
    if period is not None and is_period_locked(period):
      return LinkDocumentRefusal(code="PERIOD_LOCKED", details={"period": period})

  return LinkDocumentTarget(document=document, entry=entry)


async def link_document_to_voucher(
  session: AsyncSession,
  company_id: UUID | str,
  input_: LinkDocumentInput,
  *,
  dry_run: bool = False,
  expect_inbox_item: bool | None = None,
  user_id: UUID | str | None = None,
) -> LinkDocumentResult | LinkDocumentRefusal:
  """Link the document to the verifikat (and the line, when given), then stamp the inbox items that carry the
  document. With `dry_run` every rule runs and nothing is written. Raises when the write itself fails.

  With `input_.copy`, a document another verifikat holds gets a byte-identical copy on this one (which needs
  `user_id`, the uploader of the copy). A line change on the same verifikat is refused either way.
  `expect_inbox_item`: log a link that stamped no inbox item; defaults to whether the caller named one."""
  check = await check_document_link(session, company_id, input_)
  if isinstance(check, LinkDocumentRefusal):
    if input_.copy and check.code == "DOC_LINK_ALREADY_LINKED" and not check.details["line_change"]:
      if dry_run:
        copy_check = await check_document_link(session, company_id, input_, as_copy=True)
        if isinstance(copy_check, LinkDocumentRefusal):
          return copy_check
        return LinkDocumentResult(target=copy_check, dry_run=True, copy_of_document_id=input_.document_id)
      if not user_id:
        raise RuntimeError("document link: a copy needs the acting user")
      copied = await link_document_copy_to_voucher(session, company_id, user_id, input_)
      if isinstance(copied, LinkDocumentRefusal):
        return copied
      return LinkDocumentResult(target=copied.target, dry_run=False, document=copied.document, copy_of_document_id=copied.source_document_id)
    return check
  if dry_run:
    return LinkDocumentResult(target=check, dry_run=True)

  # The caller named this verifikat for this document (linkBasisColumns('user_confirmed') in the TS; the link basis
  # reaches link_to_journal_entry with bookkeeping's port of it, stubs/documents.csv).
  document = await bookkeeping.link_to_journal_entry(session, company_id, input_.document_id, input_.journal_entry_id, input_.journal_entry_line_id or None)
  # Best effort: the link is committed and is the legally relevant write.
  await transactions.stamp_inbox_items_for_linked_document(
    session,
    company_id,
    input_.document_id,
    input_.journal_entry_id,
    expect_inbox_item=expect_inbox_item if expect_inbox_item is not None else bool(input_.inbox_item_id),
  )
  return LinkDocumentResult(target=check, dry_run=False, document=document)


async def link_document_copy_to_voucher(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: LinkDocumentInput, *, link_basis: dict[str, Any] | None = None
) -> LinkDocumentCopyResult | LinkDocumentRefusal:
  """The same underlag on a second verifikat: a byte-identical copy archived straight onto it, the source left where
  it is, its bytes checked against the source's SHA-256 before anything is written. A verifikat that already holds
  these bytes gets nothing new, and the copy's id is derived from (source, verifikat), so a retry converges on one
  row. No inbox item and no model pass; the type is the source's. `link_basis`: why the copy is the verifikat's
  underlag; defaults to the caller having named the verifikat."""
  check = await check_document_link(session, company_id, input_, as_copy=True)
  if isinstance(check, LinkDocumentRefusal):
    return check

  source = await _read_copy_source(session, company_id, input_.document_id)
  if source is None:
    return LinkDocumentRefusal(code="NOT_FOUND", details={"resource": "document"})

  present = await repository.fetch(
    session,
    """
      SELECT * FROM document_attachments
      WHERE company_id = :c AND journal_entry_id = CAST(CAST(:je AS text) AS uuid) AND sha256_hash = :h AND is_current_version = true
      LIMIT 1
    """,
    {"c": company_id, "je": input_.journal_entry_id, "h": source["sha256_hash"]},
  )
  if present.error is not None:
    raise db_error(present.error, "document copy: target lookup failed")
  if present.first is not None:
    return LinkDocumentCopyResult(document=present.first, source_document_id=str(source["id"]), target=check, reused=True)

  document = await _store_copy(
    session,
    company_id,
    user_id,
    source,
    journal_entry_id=input_.journal_entry_id,
    # A copy onto the verifikat the caller named.
    link_basis=link_basis if link_basis is not None else bookkeeping.link_basis_columns("user_confirmed"),
    journal_entry_line_id=input_.journal_entry_line_id or None,
    idempotency_key=f"document-copy:{source['id']}:{input_.journal_entry_id}",
  )
  return LinkDocumentCopyResult(document=document, source_document_id=str(source["id"]), target=check, reused=False)


async def archive_document_copy(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, document_id: str, scope: str) -> dict[str, Any] | None:
  """A byte-identical copy of a document on no verifikat yet (a supplier invoice registered again from a document
  another verifikat holds, posting no verifikat of its own now). The copy's id is derived from (source, `scope`), so a
  retry converges on one row. None when the source is not the company's; raises when the bytes cannot be read or fail
  their check."""
  source = await _read_copy_source(session, company_id, document_id)
  if source is None:
    return None
  return await _store_copy(
    session, company_id, user_id, source, journal_entry_id=None, journal_entry_line_id=None, idempotency_key=f"document-copy:{source['id']}:{scope}"
  )


async def _read_copy_source(session: AsyncSession, company_id: UUID | str, document_id: str) -> dict[str, Any] | None:
  """The document a copy is made of, typed as the copy will be (its row's type, or its classification's when a period
  lock kept it off the row); None when it is not the company's."""
  res = await _lookup(
    session,
    """
      SELECT id, storage_path, sha256_hash, file_name, mime_type, upload_source, doc_type, journal_entry_id, journal_entry_line_id
      FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """,
    {"id": document_id, "c": company_id},
  )
  if not _is_lookup_miss(res.error):
    raise db_error(res.error, "document copy: source lookup failed")
  source = None if res.error else res.row
  if source is None:
    return None
  await fill_type_from_classification(session, [source])
  return source


async def _store_copy(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  source: dict[str, Any],
  *,
  journal_entry_id: str | None,
  journal_entry_line_id: str | None,
  idempotency_key: str,
  link_basis: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Archive the source's bytes as a row of their own, checked against the source's SHA-256 first. The bytes are
  read only from a key inside the company (storage-key.ts)."""
  stored = await bookkeeping.download_document_object_of_company(source["storage_path"], company_id)
  if stored.error is not None or stored.data is None:
    raise RuntimeError(f"document copy: failed to read the source file: {stored.error or 'no data returned'}")
  if compute_sha256(stored.data) != source["sha256_hash"]:
    raise RuntimeError("document copy: the source file failed its integrity check")
  metadata: dict[str, Any] = {
    "upload_source": source["upload_source"] or "api",
    "idempotency_key": idempotency_key,
    "extractionOwner": "none",
  }
  if journal_entry_id:
    metadata["journal_entry_id"] = journal_entry_id
    metadata["linkBasis"] = link_basis
  if journal_entry_line_id:
    metadata["journal_entry_line_id"] = journal_entry_line_id
  if source["doc_type"]:
    metadata["doc_type"] = source["doc_type"]
  return await bookkeeping.upload_document(
    session, user_id, company_id, {"name": source["file_name"], "buffer": stored.data, "type": source["mime_type"] or None}, metadata
  )
