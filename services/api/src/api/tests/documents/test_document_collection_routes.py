"""Ports of the tests of POST /documents/{id}/link (20), /documents/{id}/versions (4), GET /documents/counts (14),
/documents/inbox-available (4) and /documents/search (4).

The routes run against the migrated database. bookkeeping's createNewVersion and
getInvoiceReferencesForJournalEntries are stubs until bookkeeping lands; the cases replace them as the TS mocked the
Supabase reads behind them. The link runs its shared rules and bookkeeping's link_to_journal_entry for real.
A failed PostgREST read (the TS's queued `{ error }`) is a failed repository.fetch.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import document_service
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.documents_bucket import StoredBlob
from api.common.structured_errors import get_error_entry
from api.documents import endpoints, link_document, repository
from api.tests.documents.conftest import anonymous, insert_doc, insert_page, make_viewer, row, seed
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

JE_ID = "11111111-1111-4111-8111-111111111111"
INBOX_ID = "33333333-3333-4333-8333-333333333333"
# Route path ids are uuids: the routes answer their 404 to anything else before they read.
DOC_1 = "07d97135-5e40-5982-b76e-60a9095f9139"
TX_ID = "44444444-4444-4444-8444-444444444444"
COPY_ID = "66666666-6666-4666-8666-666666666666"


class Linker:
  """bookkeeping.link_to_journal_entry answering one call itself: the write's own refusal, after the checks passed."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.error: Exception | None = None
    monkeypatch.setattr(bookkeeping, "link_to_journal_entry", self)

  async def __call__(self, session: Any, company_id: Any, document_id: str, journal_entry_id: str, journal_entry_line_id: str | None = None) -> dict[str, Any]:
    self.calls.append((company_id, document_id, journal_entry_id, journal_entry_line_id))
    if self.error is not None:
      raise self.error
    return {"id": document_id, "journal_entry_id": journal_entry_id, "file_name": "x.pdf"}


async def scalar_of(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one()


class FailingFetch:
  """repository.fetch that answers `{ error }` for the statements matching `needle`, as the TS queued them."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, needle: str) -> None:
    self.original = repository.fetch
    self.needle = needle
    self.hits = 0
    monkeypatch.setattr(repository, "fetch", self)

  async def __call__(self, session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> repository.Fetched:
    if self.needle in sql:
      self.hits += 1
      return repository.Fetched(rows=[], error={"code": "XX000", "message": "boom"})
    return await self.original(session, sql, params)


async def inbox_item(session: AsyncSession, tenant: Seeded, document_id: UUID | None, **columns: Any) -> UUID:
  row_values = {"company_id": tenant.company_id, "user_id": tenant.user_id, "document_id": document_id, "status": "received", "source": "upload", **columns}
  names = ", ".join(row_values)
  values = ", ".join(f"CAST(:{k} AS jsonb)" if k == "extracted_data" else f":{k}" for k in row_values)
  if isinstance(row_values.get("extracted_data"), dict):
    import json

    row_values["extracted_data"] = json.dumps(row_values["extracted_data"])
  return (await session.execute(text(f"INSERT INTO invoice_inbox_items ({names}) VALUES ({values}) RETURNING id"), row_values)).scalar_one()


# ── link ────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestLink:
  """The shared rules (api.documents.link_document) run against the database; a case answers one call itself only
  where the TS did (a copy reads and archives file bytes) or where the write's refusal raced the checks."""

  async def _entry(self, session: AsyncSession, tenant: Seeded, number: int = 1, **kwargs: Any) -> UUID:
    return await insert_posted_journal_entry(session, tenant, voucher_number=number, **kwargs)

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "POST", f"/documents/{uuid4()}/link", json={"journal_entry_id": JE_ID})).status_code == 401

  async def test_returns_403_when_caller_has_read_only_role(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    await make_viewer(session, tenant)
    assert (await client.post(f"/documents/{uuid4()}/link", json={"journal_entry_id": JE_ID})).status_code == 403

  async def test_rejects_a_missing_journal_entry_id(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.post(f"/documents/{uuid4()}/link", json={})
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"

  async def test_rejects_a_non_uuid_journal_entry_id(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    linker = Linker(monkeypatch)
    res = await client.post(f"/documents/{uuid4()}/link", json={"journal_entry_id": "not-a-uuid"})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert res.json()["error"]["details"]["issues"][0]["field"] == "journal_entry_id"
    assert linker.calls == []

  async def test_links_the_document_and_stamps_the_inbox_item_that_carries_it_not_the_one_inbox_item_id_names(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await self._entry(session, tenant)
    doc = await insert_doc(session, tenant)
    carrying = await inbox_item(session, tenant, doc)
    named = await inbox_item(session, tenant, await insert_doc(session, tenant, file_name="annan.pdf"))
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry), "inbox_item_id": str(named)})
    assert (res.status_code, res.json()["data"]["id"]) == (200, str(doc))
    assert await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=doc) == {"journal_entry_id": entry}
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=carrying) == {"created_journal_entry_id": entry}
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=named) == {"created_journal_entry_id": None}

  async def test_stamps_the_inbox_item_carrying_the_document_without_inbox_item_id_too(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    """One inbox rule on every door."""
    entry = await self._entry(session, tenant)
    doc = await insert_doc(session, tenant)
    item = await inbox_item(session, tenant, doc)
    assert (await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry)})).status_code == 200
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=item) == {"created_journal_entry_id": entry}

  async def test_pins_the_document_to_the_transaction_when_transaction_id_is_given(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await self._entry(session, tenant)
    doc = await insert_doc(session, tenant)
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
    assert (await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry), "transaction_id": str(tx)})).status_code == 200
    assert await row(session, "SELECT document_id FROM transactions WHERE id = :t", t=tx) == {"document_id": doc}
    # First linked doc wins: an existing pin is never swapped.
    other = await insert_doc(session, tenant, file_name="andra.pdf")
    assert (await client.post(f"/documents/{other}/link", json={"journal_entry_id": str(entry), "transaction_id": str(tx)})).status_code == 200
    assert await row(session, "SELECT document_id FROM transactions WHERE id = :t", t=tx) == {"document_id": doc}

  async def test_does_not_touch_transactions_when_no_transaction_id_is_given(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    entry = await self._entry(session, tenant)
    doc = await insert_doc(session, tenant)
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
    assert (await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry)})).status_code == 200
    assert await row(session, "SELECT document_id FROM transactions WHERE id = :t", t=tx) == {"document_id": None}

  async def test_tolerates_a_failing_transaction_pin(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The JE link is the primary effect; the pin is row-level UX."""
    entry = await self._entry(session, tenant)
    doc = await insert_doc(session, tenant)
    failing = FailingFetch(monkeypatch, "UPDATE transactions")
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry), "transaction_id": TX_ID})
    assert (res.status_code, res.json()["data"]["id"], failing.hits) == (200, str(doc), 1)

  async def test_maps_the_document_period_lock_trigger_to_doc_upload_period_locked_with_its_way_forward(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """A lock taken after the checks: the trigger refuses the write."""
    entry = await self._entry(session, tenant)
    doc = await insert_doc(session, tenant)
    item = await inbox_item(session, tenant, doc)
    linker = Linker(monkeypatch)
    linker.error = RuntimeError("Failed to link document: Cannot attach documents to entries in a locked/closed fiscal period")
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry), "inbox_item_id": str(item)})
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["message"]) == (
      "DOC_UPLOAD_PERIOD_LOCKED",
      get_error_entry("DOC_UPLOAD_PERIOD_LOCKED").message_sv,  # type: ignore[union-attr]
    )
    # The inbox stamp must not run when the link itself failed.
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=item) == {"created_journal_entry_id": None}

  async def test_refuses_a_verifikat_in_a_locked_period_with_doc_upload_period_locked_before_the_write(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry = await self._entry(session, tenant, fiscal_period_id=tenant.fiscal_period_id)
    doc = await insert_doc(session, tenant)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": tenant.fiscal_period_id})
    linker = Linker(monkeypatch)
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry)})
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["message"]) == (
      "DOC_UPLOAD_PERIOD_LOCKED",
      get_error_entry("DOC_UPLOAD_PERIOD_LOCKED").message_sv,  # type: ignore[union-attr]
    )
    assert linker.calls == []

  async def test_maps_an_already_linked_error_to_doc_link_already_linked(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry = await self._entry(session, tenant)
    doc = await insert_doc(session, tenant)
    Linker(monkeypatch).error = RuntimeError("document already linked to another entry")
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry)})
    assert res.json()["error"]["code"] == "DOC_LINK_ALREADY_LINKED"

  @pytest.mark.needs_stub("api.bookkeeping.service.link_to_journal_entry")
  async def test_answers_409_doc_link_already_linked_not_a_500_when_the_immutability_trigger_refuses_a_raced_write(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """linkToJournalEntry types the immutability refusal as DocumentAlreadyLinkedError at f55bc8614 (bookkeeping's
    delta of document-service.ts); Fortknox's link_to_journal_entry still raises the raw text."""
    entry = await self._entry(session, tenant)
    other = await self._entry(session, tenant, 2)
    doc = await insert_doc(session, tenant)
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :d"), {"je": other, "d": doc})

    async def no_check(*_: Any, **__: Any) -> Any:
      return link_document.LinkDocumentTarget(document={"id": str(doc)}, entry={"id": str(entry)})

    monkeypatch.setattr(link_document, "check_document_link", no_check)
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry)})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "DOC_LINK_ALREADY_LINKED")

  async def test_refuses_a_document_held_by_another_verifikat_before_the_write_naming_the_holder(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await self._entry(session, tenant)
    holder = await self._entry(session, tenant, 2)
    doc = await insert_doc(session, tenant)
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :d"), {"je": holder, "d": doc})
    item = await inbox_item(session, tenant, doc)
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry)})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "DOC_LINK_ALREADY_LINKED")
    assert res.json()["error"]["details"] == {"current_journal_entry_id": str(holder)}
    assert await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=doc) == {"journal_entry_id": holder}
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=item) == {"created_journal_entry_id": None}

  async def test_refuses_a_line_of_another_verifikat_with_404_not_found_writing_nothing(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await self._entry(session, tenant)
    other = await self._entry(session, tenant, 2)
    other_line = await scalar_of(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :je LIMIT 1", je=other)
    doc = await insert_doc(session, tenant)
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry), "journal_entry_line_id": str(other_line)})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
    assert await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=doc) == {"journal_entry_id": None}

  async def test_rejects_a_journal_entry_outside_the_active_company_with_doc_link_entry_not_found(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    """Same answer whether the id is bogus or another tenant's; the document is never updated."""
    stranger = await seed(session, name="Annat AB")
    foreign = await insert_posted_journal_entry(session, stranger, voucher_number=1)
    doc = await insert_doc(session, tenant)
    item = await inbox_item(session, tenant, doc)
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(foreign), "inbox_item_id": str(item)})
    assert res.json()["error"]["code"] == "DOC_LINK_ENTRY_NOT_FOUND"
    assert await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=doc) == {"journal_entry_id": None}
    assert await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :i", i=item) == {"created_journal_entry_id": None}


class TestLinkCopy:
  """copy: true, one underlag on several verifikat (crm#1171 item 9)."""

  @pytest.fixture
  def copied(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def link(session: Any, company_id: Any, input_: link_document.LinkDocumentInput, **options: Any) -> Any:
      calls.append((company_id, input_, options))
      return link_document.LinkDocumentResult(
        target=link_document.LinkDocumentTarget(document={"id": input_.document_id}, entry={"id": input_.journal_entry_id}),
        dry_run=False,
        document={"id": COPY_ID, "file_name": "kontoutdrag.pdf", "journal_entry_id": input_.journal_entry_id},
        copy_of_document_id=input_.document_id,
      )

    monkeypatch.setattr(endpoints, "link_document_to_voucher", link)
    return calls

  async def test_passes_copy_and_the_signed_in_user_to_the_shared_rules_and_answers_with_the_copy_and_its_source(
    self, client: httpx.AsyncClient, tenant: Seeded, copied: list[Any]
  ) -> None:
    res = await client.post(f"/documents/{DOC_1}/link", json={"journal_entry_id": JE_ID, "copy": True})
    assert res.status_code == 200
    assert (res.json()["data"]["id"], res.json()["copy_of_document_id"]) == (COPY_ID, DOC_1)
    [(company_id, input_, options)] = copied
    assert (company_id, input_.document_id, input_.journal_entry_id, input_.copy) == (tenant.company_id, DOC_1, JE_ID, True)
    assert options == {"user_id": tenant.user_id}

  async def test_pins_the_copy_the_row_on_this_verifikat_to_the_transaction(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, copied: list[Any]
  ) -> None:
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
    copy = await insert_doc(session, tenant, id=UUID(COPY_ID), file_name="kontoutdrag.pdf")
    res = await client.post(f"/documents/{DOC_1}/link", json={"journal_entry_id": JE_ID, "copy": True, "transaction_id": str(tx)})
    assert res.status_code == 200
    assert await row(session, "SELECT document_id FROM transactions WHERE id = :t", t=tx) == {"document_id": copy}

  async def test_answers_a_plain_link_with_copy_of_document_id_null(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    doc = await insert_doc(session, tenant)
    res = await client.post(f"/documents/{doc}/link", json={"journal_entry_id": str(entry), "copy": True})
    assert res.status_code == 200
    assert (res.json()["data"]["id"], res.json()["copy_of_document_id"]) == (str(doc), None)

  async def test_rejects_a_copy_flag_that_is_not_a_boolean(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.post(f"/documents/{DOC_1}/link", json={"journal_entry_id": JE_ID, "copy": "yes"})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")


# ── versions ────────────────────────────────────────────────────────────────────────────────────────────────────


class Versioner:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, Any, str, dict[str, Any]]] = []

  async def __call__(self, session: Any, user_id: Any, company_id: Any, document_id: str, file: dict[str, Any]) -> dict[str, Any]:
    self.calls.append((user_id, company_id, document_id, file))
    return {"id": "doc-2", "version": 2}


@pytest.fixture
def versioner(monkeypatch: pytest.MonkeyPatch) -> Versioner:
  fake = Versioner()
  monkeypatch.setattr(bookkeeping, "create_new_version", fake)
  return fake


class StagedBucket:
  """The documents bucket readUploadedFile reads a staged upload from (the TS mocked the service-role storage)."""

  def __init__(self) -> None:
    self.objects: dict[str, bytes] = {}
    self.downloads: list[str] = []
    self.removed: list[str] = []

  async def download(self, path: str) -> tuple[Any, str | None]:
    self.downloads.append(path)
    if path not in self.objects:
      return None, "Object not found"
    return StoredBlob(self.objects[path], "application/pdf"), None

  async def remove(self, paths: list[str]) -> str | None:
    self.removed.extend(paths)
    return None


@pytest.fixture
def staged(monkeypatch: pytest.MonkeyPatch) -> StagedBucket:
  fake = StagedBucket()
  monkeypatch.setattr(document_service, "bucket", lambda: fake)
  return fake


UPLOAD_ID = "33333333-3333-4333-8333-333333333333"
STAGED_FORM = {"upload_id": UPLOAD_ID, "file_name": "kvitto.pdf", "mime_type": "application/pdf"}


class TestVersions:
  async def test_versions_a_file_staged_in_storage_like_an_inline_one(
    self, client: httpx.AsyncClient, tenant: Seeded, versioner: Versioner, staged: StagedBucket
  ) -> None:
    pending = f"documents/{tenant.company_id}/{tenant.user_id}/pending/{UPLOAD_ID}_kvitto.pdf"
    staged.objects[pending] = b"%PDF-1.4 v2"
    res = await client.post(f"/documents/{DOC_1}/versions", data=STAGED_FORM, files={"other": ("x", b"x")})
    assert res.status_code == 200
    assert staged.downloads == [pending]
    assert staged.removed == [pending]
    _user_id, _company_id, document_id, file = versioner.calls[0]
    assert (document_id, file["name"], file["type"], file["buffer"]) == (DOC_1, "kvitto.pdf", "application/pdf", b"%PDF-1.4 v2")

  async def test_returns_404_when_the_staged_file_is_not_in_storage(
    self, client: httpx.AsyncClient, tenant: Seeded, versioner: Versioner, staged: StagedBucket
  ) -> None:
    res = await client.post(f"/documents/{DOC_1}/versions", data=STAGED_FORM, files={"other": ("x", b"x")})
    assert res.status_code == 404
    assert "Ladda upp filen igen" in res.json()["error"]
    assert versioner.calls == []

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "POST", f"/documents/{uuid4()}/versions", files={"file": ("kvitto.pdf", b"%PDF", "application/pdf")})).status_code == 401

  async def test_returns_403_when_caller_has_read_only_role(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, versioner: Versioner
  ) -> None:
    await make_viewer(session, tenant)
    res = await client.post(f"/documents/{uuid4()}/versions", files={"file": ("kvitto.pdf", b"%PDF", "application/pdf")})
    assert res.status_code == 403
    assert versioner.calls == []

  async def test_returns_400_when_no_file_is_provided(self, client: httpx.AsyncClient, tenant: Seeded, versioner: Versioner) -> None:
    res = await client.post(f"/documents/{uuid4()}/versions", files={"other": ("x", b"x")})
    assert (res.status_code, res.json()) == (400, {"error": "No file provided"})

  async def test_creates_a_new_version_on_the_happy_path(self, client: httpx.AsyncClient, tenant: Seeded, versioner: Versioner) -> None:
    res = await client.post(f"/documents/{DOC_1}/versions", files={"file": ("kvitto.pdf", b"%PDF-1.4", "application/pdf")})
    assert (res.status_code, res.json()["data"]) == (200, {"id": "doc-2", "version": 2})
    user_id, company_id, document_id, file = versioner.calls[0]
    # The active company goes to the owner, which looks the original up on it (the TS's RLS-scoped read).
    assert (user_id, company_id, document_id, file["name"], file["type"]) == (tenant.user_id, tenant.company_id, DOC_1, "kvitto.pdf", "application/pdf")

  async def test_returns_400_doc_upload_period_locked_when_the_verifikat_is_in_a_locked_or_closed_year(
    self, client: httpx.AsyncClient, tenant: Seeded, versioner: Versioner, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def refused(*_args: Any) -> dict[str, Any]:
      raise RuntimeError("Failed to create new version: Cannot attach documents to entries in a locked/closed fiscal period")

    monkeypatch.setattr(bookkeeping, "create_new_version", refused)
    res = await client.post(f"/documents/{DOC_1}/versions", files={"file": ("kvitto.pdf", b"%PDF-1.4", "application/pdf")})
    assert res.status_code == 400
    entry = get_error_entry("DOC_UPLOAD_PERIOD_LOCKED")
    assert entry is not None
    assert (res.json()["error"]["code"], res.json()["error"]["message"]) == ("DOC_UPLOAD_PERIOD_LOCKED", entry.message_sv)

  async def test_still_returns_500_for_a_version_that_failed_for_another_reason(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failed(*_args: Any) -> dict[str, Any]:
      raise RuntimeError("Failed to upload new version: socket closed")

    monkeypatch.setattr(bookkeeping, "create_new_version", failed)
    res = await client.post(f"/documents/{DOC_1}/versions", files={"file": ("kvitto.pdf", b"%PDF-1.4", "application/pdf")})
    assert res.status_code == 500

  async def test_lists_the_version_chain(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    root = await insert_doc(session, tenant, is_current_version=False)
    second = await insert_doc(session, tenant, original_id=root, version=2)
    data = (await client.get(f"/documents/{second}/versions")).json()["data"]
    assert [d["id"] for d in data] == [str(root), str(second)]
    assert (await client.get(f"/documents/{uuid4()}/versions")).status_code == 404


# ── counts ──────────────────────────────────────────────────────────────────────────────────────────────────────


class InvoiceRefs:
  def __init__(self) -> None:
    self.answer: dict[str, list[str]] = {}
    self.error: Exception | None = None

  async def __call__(self, session: Any, company_id: Any, ids: list[str]) -> dict[str, list[str]]:
    if self.error is not None:
      raise self.error
    return self.answer


@pytest.fixture
def invoice_refs(monkeypatch: pytest.MonkeyPatch) -> InvoiceRefs:
  fake = InvoiceRefs()
  monkeypatch.setattr(bookkeeping, "get_invoice_references_for_journal_entries", fake)
  return fake


async def entries(session: AsyncSession, tenant: Seeded, n: int) -> list[UUID]:
  return [
    await insert_posted_journal_entry(session, tenant, voucher_number=i + 1, lines=(Line("1930", debit_amount=100), Line("3001", credit_amount=100)))
    for i in range(n)
  ]


async def supplier_invoice(session: AsyncSession, tenant: Seeded, document_id: UUID, *, registration: UUID | None = None, payment: UUID | None = None) -> UUID:
  supplier = (
    await session.execute(
      text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Leverantör AB') RETURNING id"), {"c": tenant.company_id, "u": tenant.user_id}
    )
  ).scalar_one()
  number = (await session.execute(text("SELECT count(*) + 1 FROM supplier_invoices WHERE company_id = :c"), {"c": tenant.company_id})).scalar_one()
  return (
    await session.execute(
      text("""
        INSERT INTO supplier_invoices
          (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, document_id,
           registration_journal_entry_id, payment_journal_entry_id)
        VALUES (:c, :u, :s, :n, :num, :d, :d, :doc, :reg, :pay)
        RETURNING id
      """),
      {
        "c": tenant.company_id,
        "u": tenant.user_id,
        "s": supplier,
        "n": number,
        "num": f"F-{number}",
        "d": date(2026, 6, 1),
        "doc": document_id,
        "reg": registration,
        "pay": payment,
      },
    )
  ).scalar_one()


_PAYMENT_SQL = """
  INSERT INTO supplier_invoice_payments (company_id, user_id, supplier_invoice_id, payment_date, amount, journal_entry_id)
  VALUES (:c, :u, :s, :d, 100, :e)
"""


def counts_url(ids: list[Any]) -> str:
  return f"/documents/counts?journal_entry_ids={','.join(str(i) for i in ids)}"


class TestCounts:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", counts_url([JE_ID]))).status_code == 401

  async def test_returns_400_without_journal_entry_ids(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/documents/counts")).status_code == 400

  async def test_returns_400_for_more_than_50_ids(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get(counts_url([f"id-{i}" for i in range(51)]))).status_code == 400

  async def test_returns_400_for_non_uuid_ids(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.get(counts_url([JE_ID, "registration_journal_entry_id.in.(x)"]))
    assert (res.status_code, res.json()) == (400, {"error": "journal_entry_ids must be UUIDs"})

  async def test_counts_direct_attachments_per_entry(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, invoice_refs: InvoiceRefs) -> None:
    a, b, c = await entries(session, tenant, 3)
    for entry in (a, a, b):
      await insert_doc(session, tenant, journal_entry_id=entry)
    res = await client.get(counts_url([a, b, c]))
    assert (res.status_code, res.json()["data"]) == (200, {str(a): 2, str(b): 1})

  async def test_counts_a_supplier_invoice_doc_for_both_referenced_entries(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, invoice_refs: InvoiceRefs
  ) -> None:
    a, b = await entries(session, tenant, 2)
    doc = await insert_doc(session, tenant, journal_entry_id=a)
    await supplier_invoice(session, tenant, doc, registration=a, payment=b)
    assert (await client.get(counts_url([a, b]))).json()["data"] == {str(a): 1, str(b): 1}

  async def test_ignores_an_unanchored_supplier_invoice_doc(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, invoice_refs: InvoiceRefs
  ) -> None:
    a, b, c = await entries(session, tenant, 3)
    doc = await insert_doc(session, tenant)
    si = await supplier_invoice(session, tenant, doc, registration=a, payment=b)
    await session.execute(
      text(_PAYMENT_SQL),
      {"c": tenant.company_id, "u": tenant.user_id, "s": si, "d": date(2026, 6, 1), "e": c},
    )
    assert (await client.get(counts_url([a, b, c]))).json()["data"] == {}

  async def test_counts_a_partial_payment_reference_via_supplier_invoice_payments(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, invoice_refs: InvoiceRefs
  ) -> None:
    a, b = await entries(session, tenant, 2)
    doc = await insert_doc(session, tenant, journal_entry_id=b)
    si = await supplier_invoice(session, tenant, doc)
    await session.execute(
      text(_PAYMENT_SQL),
      {"c": tenant.company_id, "u": tenant.user_id, "s": si, "d": date(2026, 6, 1), "e": a},
    )
    assert (await client.get(counts_url([a]))).json()["data"] == {str(a): 1}

  async def test_deduplicates_a_doc_that_is_both_directly_linked_and_referenced(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, invoice_refs: InvoiceRefs
  ) -> None:
    (a,) = await entries(session, tenant, 1)
    doc = await insert_doc(session, tenant, journal_entry_id=a)
    await supplier_invoice(session, tenant, doc, registration=a)
    assert (await client.get(counts_url([a]))).json()["data"] == {str(a): 1}

  async def test_never_returns_entries_the_caller_did_not_ask_about(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, invoice_refs: InvoiceRefs
  ) -> None:
    a, c = await entries(session, tenant, 2)
    doc = await insert_doc(session, tenant, journal_entry_id=c)
    await supplier_invoice(session, tenant, doc, registration=c, payment=a)
    data = (await client.get(counts_url([a]))).json()["data"]
    assert data == {str(a): 1}

  async def test_returns_500_when_a_lookup_fails(
    self, client: httpx.AsyncClient, tenant: Seeded, invoice_refs: InvoiceRefs, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    FailingFetch(monkeypatch, "FROM document_attachments")
    assert (await client.get(counts_url([JE_ID]))).status_code == 500

  async def test_reports_customer_invoices_pointing_at_an_entry_apart_from_document_counts(
    self, client: httpx.AsyncClient, tenant: Seeded, invoice_refs: InvoiceRefs
  ) -> None:
    a, b, c = (str(uuid4()) for _ in range(3))
    invoice_refs.answer = {a: ["inv-1", "inv-2"], b: ["inv-3"]}
    body = (await client.get(counts_url([a, b, c]))).json()
    assert (body["data"], body["invoice_references"]) == ({}, {a: 2, b: 1})

  async def test_never_returns_invoice_references_for_entries_the_caller_did_not_ask_about(
    self, client: httpx.AsyncClient, tenant: Seeded, invoice_refs: InvoiceRefs
  ) -> None:
    a, other = str(uuid4()), str(uuid4())
    invoice_refs.answer = {a: ["inv-1"], other: ["inv-2"]}
    assert (await client.get(counts_url([a]))).json()["invoice_references"] == {a: 1}

  async def test_returns_500_when_the_invoice_reference_lookup_fails(self, client: httpx.AsyncClient, tenant: Seeded, invoice_refs: InvoiceRefs) -> None:
    invoice_refs.error = RuntimeError("boom")
    assert (await client.get(counts_url([JE_ID]))).status_code == 500


# ── inbox-available ─────────────────────────────────────────────────────────────────────────────────────────────


class TestInboxAvailable:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", "/documents/inbox-available")).status_code == 401

  async def test_returns_an_empty_list_when_no_eligible_inbox_items(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await inbox_item(session, tenant, None)
    docs = FailingFetch(monkeypatch, "is_current_version FROM document_attachments")
    res = await client.get("/documents/inbox-available")
    assert (res.status_code, res.json()) == (200, {"data": []})
    # Documents table never queried when there are no document ids.
    assert docs.hits == 0

  async def test_joins_inbox_items_to_their_documents_and_drops_consumed_superseded_ones(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant, file_name="acme.pdf", mime_type="application/pdf", file_size_bytes=1000)
    item = await inbox_item(
      session,
      tenant,
      doc,
      source="email",
      extracted_data={"supplier": {"name": "Acme AB"}, "totals": {"total": 1250}, "invoice": {"currency": "SEK", "invoiceDate": "2026-04-28"}},
    )
    superseded = await insert_doc(session, tenant, file_name="old.pdf", is_current_version=False)
    await inbox_item(session, tenant, superseded)
    (entry,) = await entries(session, tenant, 1)
    await inbox_item(session, tenant, await insert_doc(session, tenant, journal_entry_id=entry))
    data = (await client.get("/documents/inbox-available")).json()["data"]
    created_at = (await row(session, "SELECT created_at FROM invoice_inbox_items WHERE id = :i", i=item))["created_at"]  # type: ignore[index]
    assert data == [
      {
        "inbox_item_id": str(item),
        "document_id": str(doc),
        "file_name": "acme.pdf",
        "mime_type": "application/pdf",
        "file_size_bytes": 1000,
        "source": "email",
        "created_at": created_at.isoformat(),
        "supplier_name": "Acme AB",
        "amount": 1250,
        "currency": "SEK",
        "invoice_date": "2026-04-28",
      }
    ]

  async def test_returns_an_error_envelope_when_the_inbox_query_fails(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    FailingFetch(monkeypatch, "FROM invoice_inbox_items")
    assert (await client.get("/documents/inbox-available")).status_code >= 500


# ── search ──────────────────────────────────────────────────────────────────────────────────────────────────────


class TestSearch:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", "/documents/search?q=hyra")).status_code == 401

  async def test_returns_400_for_a_missing_or_too_short_query(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/documents/search")).status_code == 400
    assert (await client.get("/documents/search?q=h")).status_code == 400

  async def test_returns_ranked_hits_from_the_search_rpc_for_the_active_company(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    doc = await insert_doc(session, tenant, file_name="hyresavtal.pdf")
    await insert_page(session, tenant, doc, 1, "Hyresavtal för lokal")
    await insert_page(session, tenant, doc, 2, "Hyran uppgår till 19 300 kr per månad")
    other = await seed(session, name="Annat AB")
    await insert_page(session, other, await insert_doc(session, other), 1, "Hyran uppgår till 19 300 kr")
    res = await client.get("/documents/search?q=19%20300&limit=5")
    hits = res.json()["data"]
    assert res.status_code == 200
    assert len(hits) == 1
    assert (hits[0]["document_id"], hits[0]["page_no"], hits[0]["file_name"]) == (str(doc), 2, "hyresavtal.pdf")
    assert "<b>" in hits[0]["headline"]

  async def test_returns_500_with_a_user_facing_message_when_the_rpc_fails(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from sqlalchemy.exc import DBAPIError

    class Pg(Exception):
      sqlstate = "XX000"

    async def boom(*_: Any) -> list[dict[str, Any]]:
      raise DBAPIError("SELECT", {}, Pg("boom"))

    monkeypatch.setattr(repository, "search_document_pages", boom)
    res = await client.get("/documents/search?q=hyra")
    assert res.status_code == 500
    assert isinstance(res.json()["error"], str)
