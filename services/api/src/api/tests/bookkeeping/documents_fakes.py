"""Test doubles for the document service tests (bookkeeping.api.12).

- FakeBucket: the documents bucket in memory, recording every call (Accounted's tests mocked storage.from(...)).
- The documents-owned stubs the service calls (api.documents.service: deletion's pins and refusal, previewPath,
  declaredDocumentType, the create_document_version RPC), faked with their TS bodies while they raise PortStub, so the
  cases run the real ports once port/documents lands.
"""

import inspect
from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import document_service
from api.bookkeeping import documents_bucket as bucket_module
from api.bookkeeping.documents_bucket import DUPLICATE_MESSAGE, NOT_FOUND_MESSAGE, ListedObject, StoredBlob
from api.common.db import sanctioned
from api.common.db_error import db_error
from api.common.port_stub import PortStub
from api.documents import service as documents
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


async def _maybe(value: Any) -> Any:
  return await value if inspect.isawaitable(value) else value


class FakeBucket:
  """The documents bucket in memory. `on_<op>` replaces an operation's answer (a function of its arguments, sync or
  async), as the TS tests' mockResolvedValue did; calls are recorded either way."""

  def __init__(self) -> None:
    self.objects: dict[str, StoredBlob] = {}
    self.calls: dict[str, list[Any]] = defaultdict(list)
    self.listing: list[ListedObject] = []
    self.ensure_calls = 0
    self.on_download: Callable[[str], Any] | None = None
    self.on_upload: Callable[[str, bytes, str], Any] | None = None
    self.on_list: Callable[[str], Any] | None = None

  async def download(self, path: str) -> tuple[StoredBlob | None, str | None]:
    self.calls["download"].append(path)
    if self.on_download is not None:
      return await _maybe(self.on_download(path))
    blob = self.objects.get(path)
    return (blob, None) if blob is not None else (None, NOT_FOUND_MESSAGE)

  async def upload(self, path: str, data: bytes, content_type: str, *, upsert: bool = False) -> str | None:
    self.calls["upload"].append((path, data, content_type, upsert))
    if self.on_upload is not None:
      return await _maybe(self.on_upload(path, data, content_type))
    if path in self.objects and not upsert:
      return DUPLICATE_MESSAGE
    self.objects[path] = StoredBlob(data, content_type)
    return None

  async def remove(self, paths: Sequence[str]) -> str | None:
    self.calls["remove"].append(list(paths))
    for path in paths:
      self.objects.pop(path, None)
    return None

  async def list(self, folder: str, *, limit: int, offset: int = 0, search: str | None = None) -> tuple[list[ListedObject] | None, str | None]:
    self.calls["list"].append((folder, limit, offset, search))
    if self.on_list is not None:
      return await _maybe(self.on_list(folder)), None
    return self.listing[offset : offset + limit], None

  async def exists(self, path: str) -> bool:
    return path in self.objects

  async def ensure(self) -> None:
    self.ensure_calls += 1


@pytest.fixture(name="bucket")
def bucket_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeBucket:
  fake = FakeBucket()
  monkeypatch.setattr(bucket_module, "documents_bucket", lambda: fake)
  document_service.reset_bucket_verified()
  return fake


# ── documents' stubs, with their TS bodies ────────────────────────────────────────────────────────────────────────────

DOCUMENT_DELETE_REFUSALS: dict[str, tuple[str, str]] = {
  "verifikat": (
    "DOC_DELETE_LINKED",
    "Underlaget är knutet till en verifikation och utgör räkenskapsinformation enligt Bokföringslagen 7 kap 2§. Räkenskapsinformation ska bevaras i minst 7 år och får inte raderas. Använd \"Ersätt med ny version\" om underlaget behöver korrigeras.",  # noqa: E501
  ),
  "supplier_invoice": (
    "DOC_DELETE_SUPPLIER_INVOICE_UNDERLAG",
    "Underlaget hör till en registrerad leverantörsfaktura och utgör räkenskapsinformation enligt Bokföringslagen (5 kap 6-7 §§ och 7 kap). Det ska bevaras i minst 7 år och får inte raderas så länge leverantörsfakturan finns kvar.",  # noqa: E501
  ),
  "expense_claim": (
    "DOC_DELETE_EXPENSE_CLAIM_UNDERLAG",
    "Underlaget hör till ett registrerat utlägg och utgör räkenskapsinformation enligt Bokföringslagen (5 kap 6-7 §§ och 7 kap). Det ska bevaras i minst 7 år och får inte raderas så länge utlägget finns kvar.",  # noqa: E501
  ),
  "booked_inbox_item": (
    "DOC_DELETE_BOOKED_INBOX_ITEM",
    "Underlaget hör till en mottagen faktura som redan har bokförts eller blivit en leverantörsfaktura. Det utgör räkenskapsinformation enligt Bokföringslagen 7 kap och ska bevaras i minst 7 år i det skick det togs emot, så det får inte raderas.",  # noqa: E501
  ),
  "bank_transaction": (
    "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION",
    "Underlaget är kopplat till en banktransaktion och kan inte tas bort. Koppla bort det från transaktionen först.",
  ),
}


def can_delete_document(doc: dict[str, Any]) -> bool:
  return not doc.get("journal_entry_id") and not doc.get("journal_entry_line_id")


def _refusal(block: str) -> documents.DocumentDeleteRefusal:
  code, message = DOCUMENT_DELETE_REFUSALS[block]
  return documents.DocumentDeleteRefusal(block=block, code=code, message=message)


def document_delete_refusal(doc: dict[str, Any], pins: documents.DocumentDeletePins) -> documents.DocumentDeleteRefusal | None:
  if not can_delete_document(doc):
    return _refusal("verifikat")
  if pins.supplier_invoice:
    return _refusal("supplier_invoice")
  if pins.expense_claim:
    return _refusal("expense_claim")
  if any(i.get("created_journal_entry_id") is not None or i.get("created_supplier_invoice_id") is not None for i in pins.inbox_items):
    return _refusal("booked_inbox_item")
  if pins.bank_transaction:
    return _refusal("bank_transaction")
  return None


PIN_READS = (
  ("supplier_invoices", "SELECT id FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid) LIMIT 1"),
  ("expense_claims", "SELECT id FROM expense_claims WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid) LIMIT 1"),
  ("transactions", "SELECT id FROM transactions WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid) LIMIT 1"),
  (
    "invoice_inbox_items",
    """SELECT created_journal_entry_id, created_supplier_invoice_id FROM invoice_inbox_items
        WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid)""",
  ),
  (
    "invoice_inbox_items",
    """SELECT created_journal_entry_id, created_supplier_invoice_id FROM invoice_inbox_items
        WHERE company_id = CAST(:c AS uuid) AND channel_context->>'peppol_xml_document_id' = CAST(:d AS text)""",
  ),
)


class PinReads:
  """read_document_delete_pins with its TS body; records the tables it read (and fails a read on request)."""

  def __init__(self) -> None:
    self.tables: list[str] = []
    self.fail_at: int | None = None

  async def __call__(self, session: AsyncSession, company_id: UUID | str, document_id: UUID | str) -> documents.DocumentDeletePins:
    params = {"c": str(company_id), "d": str(document_id)}
    results: list[list[Any]] = []
    errors: list[Any] = []
    for n, (table, sql) in enumerate(PIN_READS):
      self.tables.append(table)
      if self.fail_at == n:
        errors.append({"message": "canceling statement due to statement timeout", "code": "57014"})
        results.append([])
        continue
      try:
        async with session.begin_nested():
          results.append([dict(r) for r in (await session.execute(text(sql), params)).mappings().all()])
      except DBAPIError as e:
        errors.append(e)
        results.append([])
    for error in errors:
      raise db_error(error, None)
    supplier_invoice, expense_claim, bank_transaction, inbox_file, inbox_xml = results
    return documents.DocumentDeletePins(
      supplier_invoice=bool(supplier_invoice),
      expense_claim=bool(expense_claim),
      bank_transaction=bool(bank_transaction),
      inbox_items=[*inbox_file, *inbox_xml],
    )


def preview_path(company_id: str, document_id: str) -> str:
  """lib/documents/preview.ts previewPath (PREVIEW_VERSION 'v1')."""
  return f"previews/{company_id}/{document_id}-v1.jpg"


async def create_document_version(
  session: AsyncSession,
  user_id: UUID,
  original_doc_id: UUID,
  storage_path: str,
  file_name: str,
  file_size_bytes: int,
  mime_type: str,
  sha256_hash: str,
) -> UUID:
  """The create_document_version RPC's versioning: a new current row chained to the old one, which is superseded."""
  current = (
    (
      await session.execute(
        text("""
          SELECT id, company_id, original_id, version, upload_source, journal_entry_id, journal_entry_line_id, sha256_hash
            FROM document_attachments WHERE id = :d AND is_current_version = true FOR UPDATE
        """),
        {"d": str(original_doc_id)},
      )
    )
    .mappings()
    .first()
  )
  if current is None:
    raise RuntimeError(f"Document {original_doc_id} not found or is not the current version")
  async with sanctioned(session, "gnubok.allow_supersede"):
    new_id = (
      await session.execute(
        text("""
          INSERT INTO document_attachments (user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, version,
                                            original_id, is_current_version, uploaded_by, upload_source, digitization_date,
                                            journal_entry_id, journal_entry_line_id, prev_version_hash)
          VALUES (:u, :c, :path, :name, :size, :mime, :hash, :version, :root, true, :u, :source, now(), :je, :jel, :prev)
          RETURNING id
        """),
        {
          "u": str(user_id),
          "c": current["company_id"],
          "path": storage_path,
          "name": file_name,
          "size": file_size_bytes,
          "mime": mime_type,
          "hash": sha256_hash,
          "version": current["version"] + 1,
          "root": current["original_id"] or current["id"],
          "source": current["upload_source"],
          "je": current["journal_entry_id"],
          "jel": current["journal_entry_line_id"],
          "prev": current["sha256_hash"],
        },
      )
    ).scalar_one()
    await session.execute(
      text("UPDATE document_attachments SET is_current_version = false, superseded_by_id = :n WHERE id = :d"), {"n": new_id, "d": current["id"]}
    )
  return new_id


def _stubbed(fn: Any, *probe: Any) -> bool:
  try:
    result = fn(*probe)
  except PortStub:
    return True
  if inspect.iscoroutine(result):
    result.close()
  return False


@pytest.fixture(name="documents_owner")
def documents_owner_fixture(monkeypatch: pytest.MonkeyPatch) -> PinReads:
  """documents' functions with their TS bodies while api.documents.service still holds the stubs."""
  pins = PinReads()
  if _stubbed(documents.can_delete_document, {}):
    monkeypatch.setattr(documents, "can_delete_document", can_delete_document)
    monkeypatch.setattr(documents, "document_delete_refusal", document_delete_refusal)
    monkeypatch.setattr(documents, "read_document_delete_pins", pins)
  if _stubbed(documents.preview_path, "c", "d"):
    monkeypatch.setattr(documents, "preview_path", preview_path)
  # An async stub raises only when awaited: replaced outright while its source is the stub (DECISIONS tenancy.api.03).
  if "PortStub" in inspect.getsource(documents.create_document_version):
    monkeypatch.setattr(documents, "create_document_version", create_document_version)
  return pins
