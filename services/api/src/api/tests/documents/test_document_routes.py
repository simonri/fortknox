"""Ports of src/app/api/documents/__tests__/route.test.ts (POST /documents, 15) and
src/app/api/documents/[id]/__tests__/route.test.ts (GET and DELETE /documents/{id}, 15).

The routes run for real against the migrated database (auth, active company, write guard). What the TS mocked of
their owners is faked here the same way: bookkeeping's uploadDocument and the documents bucket's signer. The DELETE
cases that pin removeDocument's and deleteDocument's own rules (document-actions.ts, documents.api.02, and
document-service.ts, bookkeeping.api.12) seed the rows Accounted queued and are needs_stub until those land.
"""

from typing import Any
from uuid import uuid4

import httpx
import pytest
from api.bookkeeping import document_service
from api.bookkeeping import service as bookkeeping
from api.documents import preview
from api.events import bus
from api.tests.documents.conftest import anonymous, insert_doc, make_viewer, seed
from api.tests.documents.test_document_collection_routes import StagedBucket, inbox_item
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

JE_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PDF = b"%PDF-1.4\nreceipt\n%%EOF\n"
UPLOAD_ID = "33333333-3333-4333-8333-333333333333"


class UploadRecorder:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result: dict[str, Any] | Exception = {"id": "doc-1"}

  async def __call__(self, session: Any, user_id: Any, company_id: Any, file: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    self.calls.append((user_id, company_id, file, options))
    if isinstance(self.result, Exception):
      raise self.result
    return self.result


@pytest.fixture
def upload(monkeypatch: pytest.MonkeyPatch) -> UploadRecorder:
  recorder = UploadRecorder()
  monkeypatch.setattr(bookkeeping, "upload_document", recorder)
  return recorder


def files(name: str = "kvitto.pdf", content_type: str = "application/pdf", content: bytes = PDF) -> dict[str, Any]:
  return {"file": (name, content, content_type)}


class TestPostDocuments:
  async def test_returns_401_when_the_caller_is_not_authenticated(self, app: FastAPI, tenant: Seeded, upload: UploadRecorder) -> None:
    res = await anonymous(app, "POST", "/documents", files=files())
    assert res.status_code == 401
    assert upload.calls == []

  async def test_returns_400_when_no_file_is_sent(self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder) -> None:
    res = await client.post("/documents", data={"upload_source": "file_upload"}, files={"other": ("x", b"x")})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "DOC_UPLOAD_NO_FILE"
    assert upload.calls == []

  async def test_returns_400_for_a_file_type_the_archive_does_not_accept(self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder) -> None:
    res = await client.post("/documents", files=files("run.exe", "application/x-msdownload"))
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "DOC_UPLOAD_UNSUPPORTED_TYPE"
    assert upload.calls == []

  async def test_accepts_a_csv_that_windows_declares_as_excel_and_stores_it_as_text_csv(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder
  ) -> None:
    upload.result = {"id": "doc-csv", "file_name": "export.csv"}
    res = await client.post("/documents", files=files("export.csv", "application/vnd.ms-excel", b"datum;belopp\n2026-10-01;100\n"))
    assert res.status_code == 200
    file = upload.calls[0][2]
    assert (file["name"], file["type"]) == ("export.csv", "text/csv")

  async def test_returns_400_when_the_bytes_do_not_match_the_declared_type(self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder) -> None:
    upload.result = RuntimeError("Filen matchar inte den angivna filtypen")
    res = await client.post("/documents", files=files())
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "DOC_UPLOAD_INVALID_CONTENT"

  async def test_returns_400_when_the_target_verifikat_sits_in_a_locked_period(self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder) -> None:
    upload.result = RuntimeError("Cannot attach to a locked/closed fiscal period")
    res = await client.post("/documents", data={"journal_entry_id": JE_ID}, files=files())
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "DOC_UPLOAD_PERIOD_LOCKED"

  async def test_returns_500_with_a_generic_code_when_storage_fails_without_leaking_the_raw_message(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder
  ) -> None:
    upload.result = RuntimeError("Failed to upload document: bucket internals")
    res = await client.post("/documents", files=files())
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "DOC_UPLOAD_STORAGE_FAILED"
    assert "bucket internals" not in res.text

  async def test_stores_the_file_returns_the_row_and_leaves_document_uploaded_subscribers_for_after_the_response(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder
  ) -> None:
    upload.result = {"id": "doc-1", "file_name": "kvitto.pdf", "journal_entry_id": JE_ID}
    res = await client.post("/documents", data={"journal_entry_id": JE_ID}, files=files())
    assert res.status_code == 200
    assert res.json()["data"]["id"] == "doc-1"
    assert len(upload.calls) == 1
    user_id, company_id, file, metadata = upload.calls[0]
    assert (user_id, company_id) == (tenant.user_id, tenant.company_id)
    assert (file["name"], file["type"], file["buffer"]) == ("kvitto.pdf", "application/pdf", PDF)
    assert metadata == {
      "upload_source": "file_upload",
      "journal_entry_id": JE_ID,
      "journal_entry_line_id": None,
      "linkBasis": {"link_basis": "user_confirmed", "link_evidence": None},
      "deferUploadedEvent": True,
    }

  async def test_asks_for_the_content_dedupe_when_the_free_floating_arkiv_drop_sends_dedupe_by_content(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder
  ) -> None:
    upload.result = {"id": "doc-3", "journal_entry_id": None}
    res = await client.post("/documents", data={"dedupe_by_content": "true"}, files=files())
    data = res.json()["data"]
    assert res.status_code == 200
    assert upload.calls[0][3]["dedupeByContent"] is True
    assert data["id"] == "doc-3"
    assert "deduplicated" not in data and "duplicate_of" not in data

  async def test_answers_the_archived_document_with_deduplicated_and_duplicate_of_when_the_bytes_already_sit_in_underlag(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder, session: AsyncSession
  ) -> None:
    old = await insert_doc(session, tenant)
    await inbox_item(session, tenant, old)
    upload.result = {"id": str(old), "journal_entry_id": None, "deduplicated": True}
    res = await client.post("/documents", data={"dedupe_by_content": "true"}, files=files())
    assert res.status_code == 200
    assert res.json()["data"] == {"id": str(old), "journal_entry_id": None, "deduplicated": True, "duplicate_of": str(old)}
    assert len(upload.calls) == 1

  async def test_answers_the_archived_document_when_a_verifikat_already_holds_it_without_looking_for_an_inbox_item(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.documents import repository

    looked: list[str] = []
    real = repository.fetch

    async def fetch(session: Any, sql: str, params: Any = None) -> Any:
      looked.append(sql)
      return await real(session, sql, params)

    monkeypatch.setattr(repository, "fetch", fetch)
    upload.result = {"id": "doc-booked", "journal_entry_id": JE_ID, "deduplicated": True}
    res = await client.post("/documents", data={"dedupe_by_content": "true"}, files=files())
    assert res.json()["data"] == {"id": "doc-booked", "journal_entry_id": JE_ID, "deduplicated": True, "duplicate_of": "doc-booked"}
    assert not any("invoice_inbox_items" in sql for sql in looked)
    assert len(upload.calls) == 1

  @pytest.mark.parametrize("lookup", ["no inbox item carries it", "the inbox lookup fails"])
  async def test_stores_the_upload_again_when_the_archived_copy_reached_nothing(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, lookup: str
  ) -> None:
    from api.documents import repository

    # Arkiv left it out of Underlag. Another company's inbox item on the same document id never counts.
    orphan = await insert_doc(session, tenant)
    other = await seed(session, name="Annat AB")
    await inbox_item(session, other, orphan)
    if lookup == "the inbox lookup fails":

      async def failing(*_: Any) -> repository.Fetched:
        return repository.Fetched(rows=[], error={"code": "XX000", "message": "boom"})

      monkeypatch.setattr(repository, "fetch", failing)
    answers = [{"id": str(orphan), "journal_entry_id": None, "deduplicated": True}, {"id": "doc-new", "journal_entry_id": None}]
    calls: list[dict[str, Any]] = []

    async def upload(session: Any, user_id: Any, company_id: Any, file: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
      calls.append(options)
      return answers[len(calls) - 1]

    monkeypatch.setattr(bookkeeping, "upload_document", upload)
    data = (await client.post("/documents", data={"dedupe_by_content": "true"}, files=files())).json()["data"]
    assert data["id"] == "doc-new"
    assert "deduplicated" not in data
    assert len(calls) == 2
    assert calls[0]["dedupeByContent"] is True
    assert "dedupeByContent" not in calls[1]

  @pytest.mark.parametrize(
    "target", [{"journal_entry_id": JE_ID}, {"journal_entry_line_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"}], ids=["a verifikat", "a line"]
  )
  async def test_never_dedupes_an_upload_that_names_a_verifikat_or_a_line(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder, target: dict[str, str]
  ) -> None:
    # The same underlag sits on several verifikat as one copy each.
    upload.result = {"id": "doc-4", "journal_entry_id": JE_ID}
    await client.post("/documents", data={"dedupe_by_content": "true", **target}, files=files())
    assert "dedupeByContent" not in upload.calls[0][3]

  async def test_leaves_the_dedupe_off_unless_asked_for(self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder) -> None:
    # As the verifikat attachment zone and the supplier invoice form upload.
    upload.result = {"id": "doc-5", "journal_entry_id": None}
    await client.post("/documents", data={"upload_source": "file_upload"}, files=files())
    await client.post("/documents", data={"dedupe_by_content": "yes"}, files=files())
    assert "dedupeByContent" not in upload.calls[0][3]
    assert "dedupeByContent" not in upload.calls[1][3]

  async def test_falls_back_to_file_upload_for_an_upload_source_outside_the_whitelist(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder
  ) -> None:
    await client.post("/documents", data={"upload_source": "anything-goes"}, files=files())
    assert upload.calls[0][3]["upload_source"] == "file_upload"

  # Over the hosted body cap the browser stages the file in storage first (POST /documents/uploads) and sends a
  # reference instead of the bytes.
  async def test_archives_a_file_staged_in_storage_exactly_like_an_inline_one(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    staged = StagedBucket()
    monkeypatch.setattr(document_service, "bucket", lambda: staged)
    bytes_ = b"%PDF-1.4\nbig scan\n%%EOF\n"
    path = f"documents/{tenant.company_id}/{tenant.user_id}/pending/{UPLOAD_ID}_skanning.pdf"
    staged.objects[path] = bytes_
    upload.result = {"id": "doc-big", "journal_entry_id": JE_ID}
    res = await client.post("/documents", data={"upload_id": UPLOAD_ID, "file_name": "skanning.pdf", "mime_type": "application/pdf", "journal_entry_id": JE_ID})
    assert res.status_code == 200
    assert staged.downloads == [path]
    _, _, file, metadata = upload.calls[0]
    assert (file["name"], file["type"], file["buffer"]) == ("skanning.pdf", "application/pdf", bytes_)
    assert metadata["journal_entry_id"] == JE_ID

  async def test_returns_404_when_the_staged_file_is_not_in_storage(
    self, client: httpx.AsyncClient, tenant: Seeded, upload: UploadRecorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(document_service, "bucket", lambda: StagedBucket())
    res = await client.post("/documents", data={"upload_id": UPLOAD_ID, "file_name": "skanning.pdf", "mime_type": "application/pdf"})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "DOCUMENT_UPLOAD_NOT_FOUND")
    assert upload.calls == []


class Signer:
  def __init__(self) -> None:
    self.calls: list[tuple[str, int]] = []
    self.answer: tuple[str | None, str | None] = ("https://example.com/signed", None)

  async def __call__(self, storage_path: str, expires_in: int) -> tuple[str | None, str | None]:
    self.calls.append((storage_path, expires_in))
    return self.answer


@pytest.fixture
def signer(monkeypatch: pytest.MonkeyPatch) -> Signer:
  fake = Signer()
  monkeypatch.setattr(bookkeeping, "sign_documents_bucket_url", fake)
  return fake


@pytest.fixture
def accessed(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  seen: list[Any] = []
  original = bus.event_bus.emit

  async def emit(event: Any, *, session: Any) -> None:
    seen.append(event)
    await original(event, session=session)

  monkeypatch.setattr(bus.event_bus, "emit", emit)
  return seen


class TestGetDocument:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    res = await anonymous(app, "GET", f"/documents/{uuid4()}")
    assert (res.status_code, res.json()) == (401, {"error": "Unauthorized"})

  async def test_returns_404_when_the_document_is_not_found_in_the_company(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, signer: Signer
  ) -> None:
    from api.tests.documents.conftest import seed

    other = await seed(session, name="Annat AB")
    foreign = await insert_doc(session, other)
    for doc_id in (str(uuid4()), str(foreign), "doc-1"):
      res = await client.get(f"/documents/{doc_id}")
      assert (res.status_code, res.json()["error"]) == (404, "Document not found")
    assert signer.calls == []

  async def test_returns_500_when_the_signed_url_cannot_be_created(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, signer: Signer
  ) -> None:
    doc = await insert_doc(session, tenant)
    signer.answer = (None, "boom")
    res = await client.get(f"/documents/{doc}")
    assert res.status_code == 500
    assert "Failed to create download URL" in res.json()["error"]

  async def test_returns_the_document_with_a_signed_download_url_and_emits_document_accessed(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, signer: Signer, accessed: list[Any]
  ) -> None:
    path = f"documents/{tenant.user_id}/kvitto.pdf"
    doc = await insert_doc(session, tenant, file_name="kvitto.pdf", storage_path=path)
    res = await client.get(f"/documents/{doc}")
    assert res.status_code == 200
    body = res.json()["data"]
    assert (body["id"], body["download_url"]) == (str(doc), "https://example.com/signed")
    assert signer.calls == [(path, 3600)]
    events = [e for e in accessed if e.type == "document.accessed"]
    assert len(events) == 1
    wire = events[0].payload.to_wire()
    assert wire["document"] == {"id": str(doc), "file_name": "kvitto.pdf"}
    assert (wire["userId"], wire["companyId"]) == (str(tenant.user_id), str(tenant.company_id))

  async def test_signs_attachments_stored_under_another_company_member_folder(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, signer: Signer
  ) -> None:
    path = "documents/other-member/leverantorsfaktura.pdf"
    doc = await insert_doc(session, tenant, file_name="leverantorsfaktura.pdf", storage_path=path)
    res = await client.get(f"/documents/{doc}")
    assert res.status_code == 200
    assert res.json()["data"]["download_url"] == "https://example.com/signed"
    assert signer.calls == [(path, 3600)]

  @pytest.mark.parametrize(
    "storage_path",
    [
      "documents/{other}/user-9/1767000000000_faktura.pdf",
      "documents/{company}/../{other}/user-9/1767000000000_faktura.pdf",
      "user-9/{other}/inbox/faktura.pdf",
    ],
    ids=["another company folder", "a key that leaves the company folder", "a key outside the documents root"],
  )
  async def test_answers_404_and_signs_nothing_for_a_row_whose_key_is_not_the_companys(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, signer: Signer, accessed: list[Any], storage_path: str
  ) -> None:
    doc = await insert_doc(session, tenant, storage_path=storage_path.format(company=tenant.company_id, other=uuid4()))
    res = await client.get(f"/documents/{doc}")
    assert (res.status_code, res.json()["error"]) == (404, "Document not found")
    assert signer.calls == []
    assert [e for e in accessed if e.type == "document.accessed"] == []


async def hold(session: AsyncSession, tenant: Seeded, doc: Any, pin: str) -> None:
  """Seed the record that holds `doc`, as readDocumentDeletePins reads it (deletion.ts): a supplier invoice's or an
  utlägg's underlag, the file of a booked inbox item, the received Peppol XML of an inbox item turned into a supplier
  invoice, a bank transaction's underlag."""
  from datetime import date

  from api.tests.fixtures.pg import insert_transaction

  params = {"c": tenant.company_id, "u": tenant.user_id, "d": doc}
  if pin == "supplier_invoice":
    supplier = (await session.execute(text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Lev AB') RETURNING id"), params)).scalar_one()
    await session.execute(
      text("""
        INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, document_id)
        VALUES (:c, :u, :s, 1, 'F-1', :day, :day, :d)
      """),
      {**params, "s": supplier, "day": date(2026, 6, 1)},
    )
  elif pin == "expense_claim":
    await session.execute(
      text("""
        INSERT INTO expense_claims (company_id, user_id, claimant_name, description, expense_date, amount_sek, expense_account, document_id)
        VALUES (:c, :u, 'Anna', 'Lunch', :day, 100, '5810', :d)
      """),
      {**params, "day": date(2026, 6, 1)},
    )
  elif pin == "booked_inbox_file":
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=7)
    await session.execute(
      text("""
        INSERT INTO invoice_inbox_items (company_id, user_id, document_id, created_journal_entry_id, status, source)
        VALUES (:c, :u, :d, :e, 'received', 'upload')
      """),
      {**params, "e": entry},
    )
  elif pin == "booked_peppol_xml":
    supplier = (await session.execute(text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Lev AB') RETURNING id"), params)).scalar_one()
    si = (
      await session.execute(
        text("""
          INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
          VALUES (:c, :u, :s, 2, 'F-2', :day, :day) RETURNING id
        """),
        {**params, "s": supplier, "day": date(2026, 6, 1)},
      )
    ).scalar_one()
    await session.execute(
      text("""
        INSERT INTO invoice_inbox_items (company_id, user_id, created_supplier_invoice_id, status, source, channel_context)
        VALUES (:c, :u, :si, 'received', 'peppol', jsonb_build_object('channel', 'peppol', 'peppol_xml_document_id', CAST(:d AS text)))
      """),
      {**params, "si": si, "d": str(doc)},
    )
  elif pin == "bank_transaction":
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": tx})


class TestDeleteDocument:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    res = await anonymous(app, "DELETE", f"/documents/{uuid4()}")
    assert (res.status_code, res.json()) == (401, {"error": "Unauthorized"})

  async def test_returns_403_when_caller_has_read_only_role(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    await make_viewer(session, tenant)
    res = await client.delete(f"/documents/{uuid4()}")
    assert res.status_code == 403

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_returns_404_when_document_not_found_in_company(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.delete(f"/documents/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DOC_NOT_FOUND"

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_returns_409_with_bfl_message_when_doc_is_linked_to_a_journal_entry(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=99)
    doc = await insert_doc(session, tenant, journal_entry_id=entry)
    res = await client.delete(f"/documents/{doc}")
    assert res.status_code == 409
    assert "Bokföringslagen" in res.json()["error"]["message"]
    assert "7 kap" in res.json()["error"]["message"]

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_deletes_the_row_and_emits_document_deleted_on_an_unlinked_doc(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, accessed: list[Any]
  ) -> None:
    doc = await insert_doc(session, tenant, file_name="kvitto.pdf")
    res = await client.delete(f"/documents/{doc}")
    assert (res.status_code, res.json()["data"]) == (200, {"id": str(doc), "deleted": True})
    assert (await session.execute(text("SELECT count(*) FROM document_attachments WHERE id = :d"), {"d": doc})).scalar_one() == 0
    assert [e.type for e in accessed] == ["document.deleted"]

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_returns_409_with_bfl_message_when_the_db_trigger_blocks_deletion(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    doc = await insert_doc(session, tenant)
    # The row reads loose to the application check, the trigger sees the link: the race the backstop exists for.
    await session.execute(text("ALTER TABLE document_attachments DISABLE TRIGGER USER"))
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = :d"), {"e": entry, "d": doc})
    await session.execute(text("ALTER TABLE document_attachments ENABLE TRIGGER USER"))
    res = await client.delete(f"/documents/{doc}")
    assert res.status_code == 409
    assert "Bokföringslagen" in res.json()["error"]["message"]

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_returns_409_doc_delete_linked_for_a_document_linked_only_at_a_verifikat_line(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    line = (await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1"), {"e": entry})).scalar_one()
    doc = await insert_doc(session, tenant, journal_entry_line_id=line)
    res = await client.delete(f"/documents/{doc}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "DOC_DELETE_LINKED"
    assert "7 kap" in res.json()["error"]["message"]

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_returns_409_document_delete_blocked_by_transaction_when_a_bank_transaction_pins_the_document(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    from api.tests.fixtures.pg import insert_transaction

    doc = await insert_doc(session, tenant)
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": tx})
    res = await client.delete(f"/documents/{doc}")
    body = res.json()["error"]
    assert res.status_code == 409
    assert body["code"] == "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION"
    assert "banktransaktion" in body["message"]
    assert "bank transaction" in body["message_en"]

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  @pytest.mark.parametrize(
    ("pin", "code", "sv", "en"),
    [
      ("supplier_invoice", "DOC_DELETE_SUPPLIER_INVOICE_UNDERLAG", "registrerad leverantörsfaktura", "supplier invoice"),
      ("expense_claim", "DOC_DELETE_EXPENSE_CLAIM_UNDERLAG", "registrerat utlägg", "expense claim"),
      ("booked_inbox_file", "DOC_DELETE_BOOKED_INBOX_ITEM", "redan har bokförts", "already been booked"),
      ("booked_peppol_xml", "DOC_DELETE_BOOKED_INBOX_ITEM", "i det skick det togs emot", "form it was received"),
      ("bank_transaction", "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION", "banktransaktion", "bank transaction"),
    ],
  )
  async def test_returns_409_for_a_record_that_holds_the_document_deleting_nothing(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, pin: str, code: str, sv: str, en: str
  ) -> None:
    doc = await insert_doc(session, tenant)
    await hold(session, tenant, doc, pin)
    res = await client.delete(f"/documents/{doc}")
    body = res.json()["error"]
    assert (res.status_code, body["code"]) == (409, code)
    assert sv in body["message"] and en in body["message_en"]
    assert (await session.execute(text("SELECT count(*) FROM document_attachments WHERE id = :d"), {"d": doc})).scalar_one() == 1

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_deletes_a_loose_document_whose_inbox_item_was_never_booked(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    doc = await insert_doc(session, tenant)
    await session.execute(
      text("INSERT INTO invoice_inbox_items (company_id, user_id, document_id, status, source) VALUES (:c, :u, :d, 'received', 'upload')"),
      {"c": tenant.company_id, "u": tenant.user_id, "d": doc},
    )
    res = await client.delete(f"/documents/{doc}")
    assert (res.status_code, res.json()["data"]) == (200, {"id": str(doc), "deleted": True})


class RemovingBucket:
  """The documents bucket deleteDocument removes the erased row's files from (the TS mocked the service-role storage)."""

  def __init__(self) -> None:
    self.removed: list[list[str]] = []

  async def remove(self, paths: list[str]) -> str | None:
    self.removed.append(list(paths))
    return None


@pytest.fixture
def removing(monkeypatch: pytest.MonkeyPatch) -> RemovingBucket:
  from api.bookkeeping import document_service

  fake = RemovingBucket()
  monkeypatch.setattr(document_service, "bucket", lambda: fake)
  return fake


class TestDeleteDocumentFiles:
  """deleteDocument's file cleanup after the row is gone (document-service.ts at f55bc8614, bookkeeping.delta.28)."""

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_keeps_a_file_another_row_still_names_and_removes_the_rest(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, removing: RemovingBucket
  ) -> None:
    legacy = f"documents/{tenant.user_id}/kvitto.pdf"
    doc = await insert_doc(session, tenant, file_name="kvitto.pdf", storage_path=legacy)
    # A copy of the file on another verifikat names the same key.
    await insert_doc(session, tenant, file_name="kvitto.pdf", storage_path=legacy)
    res = await client.delete(f"/documents/{doc}")
    assert res.status_code == 200
    assert removing.removed == [[f"documents/{tenant.company_id}/{tenant.user_id}/kvitto.pdf", preview.preview_path(str(tenant.company_id), str(doc))]]

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_removes_the_legacy_key_a_repointed_row_was_copied_from(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, removing: RemovingBucket
  ) -> None:
    """The TS case's second half (the rows naming a key cannot be read, so every file is kept) mocked a failed read
    that a real database does not give; it is left to the owner's own suite (document-service.test.ts)."""
    repointed = f"documents/{tenant.company_id}/{tenant.user_id}/kvitto.pdf"
    doc = await insert_doc(session, tenant, file_name="kvitto.pdf", storage_path=repointed)
    assert (await client.delete(f"/documents/{doc}")).status_code == 200
    assert removing.removed == [[repointed, f"documents/{tenant.user_id}/kvitto.pdf", preview.preview_path(str(tenant.company_id), str(doc))]]

  @pytest.mark.needs_stub("api.bookkeeping.service.delete_document")
  async def test_removes_only_keys_inside_the_company(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, removing: RemovingBucket) -> None:
    """A row whose key is in another company's folder loses its row, not that file."""
    doc = await insert_doc(session, tenant, file_name="faktura.pdf", storage_path=f"documents/{uuid4()}/user-9/1767000000000_faktura.pdf")
    assert (await client.delete(f"/documents/{doc}")).status_code == 200
    # The company's own preview goes; the other folder's object is never named.
    assert removing.removed == [[preview.preview_path(str(tenant.company_id), str(doc))]]
