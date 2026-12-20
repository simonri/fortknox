"""Port of src/lib/documents/__tests__/link-document-copy.test.ts: link_document_copy_to_voucher (crm#1207), the same
underlag on a second verifikat. A document row holds one verifikat for good, so the second one gets a byte-identical
copy archived straight onto it; the source never moves. The rules run against the migrated database instead of the
TS's queued reads; the storage read and bookkeeping's upload_document are replaced as the TS mocked them."""

import hashlib
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.document_service import StoredObject
from api.documents import link_document
from api.documents.link_document import LinkDocumentInput, LinkDocumentRefusal, LinkDocumentTarget
from api.tests.documents.conftest import insert_classification, insert_doc, row, seed
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BYTES = b"%PDF-1.7 the supplier invoice"
SHA = hashlib.sha256(BYTES).hexdigest()


class Storage:
  """downloadDocumentObject and uploadDocument as the TS mocked them."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, data: bytes = BYTES) -> None:
    self.data = data
    self.downloads: list[str] = []
    self.uploads: list[tuple[Any, ...]] = []

    async def download(storage_path: str, company_id: Any) -> StoredObject:
      self.downloads.append(storage_path)
      return StoredObject(data=self.data)

    async def upload(session: AsyncSession, user_id: Any, company_id: Any, file: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
      self.uploads.append((user_id, company_id, file, metadata))
      return {"id": "copy-1", "file_name": file["name"], "journal_entry_id": metadata.get("journal_entry_id"), "sha256_hash": SHA}

    monkeypatch.setattr(bookkeeping, "download_document_object_of_company", download)
    monkeypatch.setattr(bookkeeping, "upload_document", upload)


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> Storage:
  return Storage(monkeypatch)


async def _setup(session: AsyncSession, **source: Any) -> tuple[Seeded, UUID, UUID, UUID]:
  """The original verifikat holding the supplier invoice, and its correction (A27) in an open period."""
  s = await seed(session)
  original = await insert_posted_journal_entry(session, s, voucher_number=22, fiscal_period_id=s.fiscal_period_id)
  correction = await insert_posted_journal_entry(session, s, voucher_number=27, fiscal_period_id=s.fiscal_period_id)
  columns = {
    "file_name": "faktura.pdf",
    "storage_path": f"documents/{s.company_id}/{s.user_id}/faktura.pdf",
    "sha256_hash": SHA,
    "upload_source": "api",
    "journal_entry_id": original,
  }
  doc = await insert_doc(session, s, **(columns | source))
  return s, doc, original, correction


async def _lock(session: AsyncSession, s: Seeded) -> None:
  await session.execute(text("UPDATE fiscal_periods SET locked_at = '2026-09-01T00:00:00Z' WHERE id = :id"), {"id": s.fiscal_period_id})


def _input(doc: UUID, entry: UUID, **kwargs: Any) -> LinkDocumentInput:
  return LinkDocumentInput(document_id=str(doc), journal_entry_id=str(entry), **kwargs)


async def _source_untouched(session: AsyncSession, doc: UUID, holder: UUID) -> None:
  assert await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=doc) == {"journal_entry_id": holder}


class TestCheckDocumentLinkAsCopy:
  async def test_lets_a_document_held_by_another_verifikat_through_without_reading_the_holder(self, session: AsyncSession) -> None:
    s, doc, _original, correction = await _setup(session)
    result = await link_document.check_document_link(session, s.company_id, _input(doc, correction), as_copy=True)
    assert isinstance(result, LinkDocumentTarget)


class TestLinkDocumentCopyToVoucher:
  async def test_copies_nothing_from_a_source_row_whose_key_is_not_inside_the_company(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real download refuses a key outside the company without fetching it."""
    s, doc, _original, correction = await _setup(session, storage_path="documents/company-2/user-9/faktura.pdf")
    uploads: list[Any] = []
    monkeypatch.setattr(bookkeeping, "upload_document", lambda *a, **k: uploads.append(a))
    with pytest.raises(RuntimeError, match="failed to read the source file"):
      await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction))
    assert uploads == []

  async def test_archives_a_byte_identical_copy_on_the_verifikat_provenance_kept_the_source_untouched(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, original, correction = await _setup(session)
    result = await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction))
    assert not isinstance(result, LinkDocumentRefusal)
    assert (result.reused, result.source_document_id, result.document["id"], result.document["journal_entry_id"]) == (
      False,
      str(doc),
      "copy-1",
      str(correction),
    )
    assert storage.downloads == [f"documents/{s.company_id}/{s.user_id}/faktura.pdf"]
    [(user_id, company_id, file, meta)] = storage.uploads
    assert (user_id, company_id) == (s.user_id, s.company_id)
    assert (file["name"], file["type"]) == ("faktura.pdf", "application/pdf")
    assert hashlib.sha256(file["buffer"]).hexdigest() == SHA
    assert meta == {
      "upload_source": "api",
      "journal_entry_id": str(correction),
      "linkBasis": {"link_basis": "user_confirmed", "link_evidence": None},
      "idempotency_key": f"document-copy:{doc}:{correction}",
      "extractionOwner": "none",
    }
    # The source document is never written: its link is permanent.
    await _source_untouched(session, doc, original)

  async def test_gives_the_copy_the_type_the_source_already_has_so_it_never_lands_untyped(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, correction = await _setup(session, doc_type="bank_statement")
    await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction))
    assert storage.uploads[0][3]["doc_type"] == "bank_statement"

  async def test_takes_the_type_from_the_classification_when_the_period_lock_kept_it_off_the_source_row(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, correction = await _setup(session)
    await insert_classification(session, s, doc, doc_type="tax_account_statement")
    await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction))
    assert storage.uploads[0][3]["doc_type"] == "tax_account_statement"

  async def test_leaves_the_type_off_when_the_source_has_none_so_the_copy_is_typed_as_before(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, correction = await _setup(session, journal_entry_id=None)
    await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction))
    assert "doc_type" not in storage.uploads[0][3]

  async def test_pins_the_copy_to_the_line_when_one_is_given(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, correction = await _setup(session)
    line = (await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :je LIMIT 1"), {"je": correction})).scalar_one()
    await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction, journal_entry_line_id=str(line)))
    meta = storage.uploads[0][3]
    assert (meta["journal_entry_id"], meta["journal_entry_line_id"]) == (str(correction), str(line))

  async def test_writes_nothing_when_the_verifikat_already_holds_these_exact_bytes(self, session: AsyncSession, storage: Storage) -> None:
    """A retried approval."""
    s, doc, _original, correction = await _setup(session)
    present = await insert_doc(session, s, sha256_hash=SHA, journal_entry_id=correction)
    result = await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction))
    assert not isinstance(result, LinkDocumentRefusal)
    assert (result.reused, result.document["id"]) == (True, present)
    assert storage.downloads == [] and storage.uploads == []

  async def test_refuses_to_copy_a_file_whose_bytes_no_longer_match_the_archived_hash(self, session: AsyncSession, storage: Storage) -> None:
    storage.data = b"something else"
    s, doc, _original, correction = await _setup(session)
    with pytest.raises(RuntimeError, match="integrity check"):
      await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction))
    assert storage.uploads == []

  async def test_refuses_a_verifikat_in_a_locked_period_before_reading_or_writing_any_file(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, correction = await _setup(session)
    await _lock(session, s)
    result = await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, correction))
    assert isinstance(result, LinkDocumentRefusal) and result.code == "PERIOD_LOCKED"
    assert storage.downloads == [] and storage.uploads == []

  async def test_answers_not_found_for_a_verifikat_outside_the_company(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, _correction = await _setup(session)
    other = await seed(session)
    foreign = await insert_posted_journal_entry(session, other, voucher_number=1, fiscal_period_id=other.fiscal_period_id)
    result = await link_document.link_document_copy_to_voucher(session, s.company_id, s.user_id, _input(doc, foreign))
    assert result == LinkDocumentRefusal(code="NOT_FOUND", details={"resource": "journal_entry", "field": "journal_entry_id"})
    assert storage.uploads == []


class TestLinkDocumentToVoucherWithCopy:
  """crm#1171 item 9: the one door every caller uses."""

  async def test_copies_a_document_another_verifikat_holds_naming_the_source_the_source_is_never_written(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, original, correction = await _setup(session)
    result = await link_document.link_document_to_voucher(session, s.company_id, _input(doc, correction, copy=True), user_id=s.user_id)
    assert not isinstance(result, LinkDocumentRefusal)
    assert (result.dry_run, result.copy_of_document_id) == (False, str(doc))
    assert result.document is not None and (result.document["id"], result.document["journal_entry_id"]) == ("copy-1", str(correction))
    assert len(storage.uploads) == 1
    await _source_untouched(session, doc, original)

  async def test_a_dry_run_says_a_copy_would_be_made_and_writes_nothing(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, correction = await _setup(session)
    result = await link_document.link_document_to_voucher(session, s.company_id, _input(doc, correction, copy=True), dry_run=True)
    assert not isinstance(result, LinkDocumentRefusal)
    assert (result.dry_run, result.copy_of_document_id) == (True, str(doc))
    assert storage.downloads == [] and storage.uploads == []

  async def test_links_a_free_document_itself_no_copy_when_nothing_else_holds_it(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, correction = await _setup(session, journal_entry_id=None)
    result = await link_document.link_document_to_voucher(session, s.company_id, _input(doc, correction, copy=True), dry_run=True)
    assert not isinstance(result, LinkDocumentRefusal)
    assert (result.dry_run, result.copy_of_document_id) == (True, None)

  async def test_without_copy_a_document_another_verifikat_holds_is_refused_as_before(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, original, correction = await _setup(session)
    result = await link_document.link_document_to_voucher(session, s.company_id, _input(doc, correction), user_id=s.user_id)
    assert isinstance(result, LinkDocumentRefusal) and result.code == "DOC_LINK_ALREADY_LINKED"
    assert result.details["current_journal_entry_id"] == str(original)
    assert storage.uploads == []

  async def test_refuses_a_copy_into_a_locked_period_and_never_copies_without_the_acting_user(self, session: AsyncSession, storage: Storage) -> None:
    s, doc, _original, correction = await _setup(session)
    with pytest.raises(RuntimeError, match="acting user"):
      await link_document.link_document_to_voucher(session, s.company_id, _input(doc, correction, copy=True))
    await _lock(session, s)
    result = await link_document.link_document_to_voucher(session, s.company_id, _input(doc, correction, copy=True), user_id=s.user_id)
    assert isinstance(result, LinkDocumentRefusal) and result.code == "PERIOD_LOCKED"
    assert storage.uploads == []
