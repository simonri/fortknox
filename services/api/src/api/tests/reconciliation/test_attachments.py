"""Port of src/lib/reconciliation/__tests__/attachments.test.ts (13 cases).

The TS mocked attachments-store and the Supabase storage client; here the store functions are replaced the same way
(Recorder, the vi.fn()s) and the bucket is a local one, except where a case only needs the real rows.
"""

import re
from typing import Any

import pytest
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.reconciliation import attachments_store as store
from api.reconciliation.attachments import (
  ReconciliationAttachmentError,
  attach_underlag,
  attachment_storage_path,
  display_file_name,
  download_underlag,
  list_attachments,
  remove_underlag,
)
from api.tests.reconciliation.conftest import Recorder
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPANY = "company-1"
USER = "user-1"
# %PDF-1.4 header followed by padding: passes the magic-byte check.
PDF_BYTES = "%PDF-1.4\n%âãÏÓ\n1 0 obj\n<<>>\nendobj\n".encode()


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "11111111-1111-4111-8111-111111111111",
    "account_key": "manual:2350",
    "through_date": "2026-12-31",
    "file_name": "engagemangsbesked.pdf",
    "mime_type": "application/pdf",
    "size_bytes": len(PDF_BYTES),
    "storage_bucket": "documents",
    "storage_path": f"documents/{COMPANY}/reconciliation/manual_2350/2026-12-31/x_engagemangsbesked.pdf",
    "sha256": "ab" * 32,
    "note": None,
    "uploaded_by": USER,
    "uploaded_at": "2027-01-10T08:00:00Z",
    "removed_at": None,
    "removed_by": None,
    "removed_reason": None,
    **overrides,
  }


class TestAttachmentStoragePath:
  async def test_lives_under_documents_company_with_the_key_colon_replaced(self) -> None:
    p = attachment_storage_path(COMPANY, "manual:2350", "2026-12-31", "Kontoutdrag dec/2026.pdf", "abc")
    assert p == f"documents/{COMPANY}/reconciliation/manual_2350/2026-12-31/abc_Kontoutdrag_dec_2026.pdf"

  async def test_never_puts_non_ascii_in_the_key(self) -> None:
    """O13: Storage refused such a key with "Invalid key"."""
    p = attachment_storage_path(COMPANY, "skattekonto", "2026-10-26", "Byrån - Skattekontoutdrag - 2026-01-01 -- 2026-10-26.pdf", "abc")
    assert p == f"documents/{COMPANY}/reconciliation/skattekonto/2026-10-26/abc_Byr_n_-_Skattekontoutdrag_-_2026-01-01_--_2026-10-26.pdf"
    assert re.fullmatch(r"[\w/!.*'() &$@=;:+,?-]+", p, re.ASCII)

  async def test_display_name_drops_control_characters_and_cuts_at_180_utf16_units(self) -> None:
    assert display_file_name(" a\x00b\x1fc\\d ") == "abc_d"
    assert display_file_name(" \x01 ") == "underlag"
    assert len(display_file_name("x" * 300)) == 180


class TestListAttachments:
  async def test_returns_the_public_shape_and_rejects_a_bad_scope(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "list_attachment_rows", Recorder([row()]))
    result = await list_attachments(session, COMPANY, "manual:2350", "2026-12-31")
    assert "storage_path" not in result[0]
    assert result[0]["file_name"] == "engagemangsbesked.pdf"
    with pytest.raises(ReconciliationAttachmentError) as bad_key:
      await list_attachments(session, COMPANY, "2350", "2026-12-31")
    assert bad_key.value.code == "INVALID_ACCOUNT_KEY"
    with pytest.raises(ReconciliationAttachmentError) as bad_date:
      await list_attachments(session, COMPANY, "manual:2350", "31/12/2026")
    assert bad_date.value.code == "INVALID_DATE"
    # V8's Date.parse takes any day 01-31 for the shape and refuses day 32 or month 13.
    await list_attachments(session, COMPANY, "manual:2350", "2026-02-30")
    with pytest.raises(ReconciliationAttachmentError):
      await list_attachments(session, COMPANY, "manual:2350", "2026-02-32")
    with pytest.raises(ReconciliationAttachmentError):
      await list_attachments(session, COMPANY, "manual:2350", "2026-13-01")


class TestAttachUnderlag:
  async def test_validates_hashes_uploads_to_the_documents_bucket_then_records_the_row(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, bucket: LocalDocumentsBucket
  ) -> None:
    uploads = Recorder(None)
    real_upload = bookkeeping.upload_documents_bucket_object

    async def upload(*args: Any, **kwargs: Any) -> str | None:
      await uploads(*args, **kwargs)
      return await real_upload(*args, **kwargs)

    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", upload)
    inserted: list[tuple[Any, Any, dict[str, Any]]] = []

    async def insert(s: Any, c: Any, given: dict[str, Any]) -> dict[str, Any]:
      inserted.append((s, c, given))
      return row(**given)

    monkeypatch.setattr(store, "insert_attachment_row", insert)
    result = await attach_underlag(
      session,
      COMPANY,
      USER,
      "manual:2350",
      {
        "through_date": "2026-12-31",
        "note": "  Engagemangsbesked  ",
        "file": {"name": "engagemangsbesked.pdf", "type": "application/pdf", "size": len(PDF_BYTES), "buffer": PDF_BYTES},
      },
    )
    (path, data, content_type), kwargs = uploads.calls[0]
    assert re.match(rf"^documents/{COMPANY}/reconciliation/manual_2350/2026-12-31/", path)
    assert (content_type, kwargs) == ("application/pdf", {"upsert": False})
    assert data == PDF_BYTES
    blob, error = await bucket.download(path)
    assert error is None and blob is not None and blob.data == PDF_BYTES
    s, c, given = inserted[0]
    assert (s, c) == (session, COMPANY)
    assert given["account_key"] == "manual:2350"
    assert given["through_date"] == "2026-12-31"
    assert given["note"] == "Engagemangsbesked"
    assert given["uploaded_by"] == USER
    assert given["storage_bucket"] == "documents"
    assert re.fullmatch(r"[0-9a-f]{64}", given["sha256"])
    assert result["file_name"] == "engagemangsbesked.pdf"

  async def test_stores_a_swedish_file_name_under_an_ascii_key_but_keeps_the_name_as_uploaded_on_the_row(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    uploads = Recorder(None)
    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", uploads)
    inserted: list[dict[str, Any]] = []

    async def insert(_s: Any, _c: Any, given: dict[str, Any]) -> dict[str, Any]:
      inserted.append(given)
      return row(**given)

    monkeypatch.setattr(store, "insert_attachment_row", insert)
    name = "Bokförda transaktioner _ Skatteverket q3-26.pdf"
    result = await attach_underlag(
      session,
      COMPANY,
      USER,
      "skattekonto",
      {"through_date": "2026-10-23", "file": {"name": name, "type": "application/pdf", "size": len(PDF_BYTES), "buffer": PDF_BYTES}},
    )
    path = uploads.calls[0][0][0]
    assert re.search(r"/[0-9a-f-]{36}_Bokf_rda_transaktioner_Skatteverket_q3-26\.pdf$", path)
    assert not re.search(r"[^\x20-\x7e]", path)
    assert (inserted[0]["file_name"], inserted[0]["storage_path"]) == (name, path)
    assert result["file_name"] == name

  async def test_refuses_unsupported_types_and_content_that_does_not_match_the_declared_type_without_uploading(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    uploads = Recorder(None)
    inserts = Recorder(row())
    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", uploads)
    monkeypatch.setattr(store, "insert_attachment_row", inserts)
    with pytest.raises(ReconciliationAttachmentError):
      await attach_underlag(
        session,
        COMPANY,
        USER,
        "manual:2350",
        {"through_date": "2026-12-31", "file": {"name": "x.csv", "type": "text/csv", "size": 10, "buffer": bytes(10)}},
      )
    with pytest.raises(ReconciliationAttachmentError) as mismatch:
      await attach_underlag(
        session,
        COMPANY,
        USER,
        "manual:2350",
        {"through_date": "2026-12-31", "file": {"name": "x.pdf", "type": "application/pdf", "size": 10, "buffer": bytes(10)}},
      )
    assert mismatch.value.code == "INVALID_FILE"
    assert uploads.calls == []
    assert inserts.calls == []

  async def test_does_not_record_a_row_when_the_upload_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", Recorder("bucket down"))
    inserts = Recorder(row())
    monkeypatch.setattr(store, "insert_attachment_row", inserts)
    with pytest.raises(Exception, match="bucket down"):
      await attach_underlag(
        session,
        COMPANY,
        USER,
        "manual:2350",
        {"through_date": "2026-12-31", "file": {"name": "x.pdf", "type": "application/pdf", "size": len(PDF_BYTES), "buffer": PDF_BYTES}},
      )
    assert inserts.calls == []


class TestRemoveUnderlag:
  async def test_stamps_an_active_row_refuses_a_removed_one_and_returns_none_for_an_unknown_id(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    get_row = Recorder(row())
    stamp = Recorder(row(removed_at="2027-01-11T08:00:00Z", removed_by=USER, removed_reason="fel fil"))
    monkeypatch.setattr(store, "get_attachment_row", get_row)
    monkeypatch.setattr(store, "stamp_attachment_removed", stamp)
    removed = await remove_underlag(session, COMPANY, USER, "manual:2350", row()["id"], reason=" fel fil ")
    assert removed is not None and removed["removed_reason"] == "fel fil"
    assert stamp.calls[0] == ((session, COMPANY, row()["id"]), {"removed_by": USER, "reason": "fel fil"})

    get_row.result = row(removed_at="2027-01-11T08:00:00Z", removed_by=USER)
    with pytest.raises(ReconciliationAttachmentError) as gone:
      await remove_underlag(session, COMPANY, USER, "manual:2350", row()["id"])
    assert gone.value.code == "ALREADY_REMOVED"

    get_row.result = None
    assert await remove_underlag(session, COMPANY, USER, "manual:2350", row()["id"]) is None


class TestDownloadUnderlag:
  async def test_reads_the_file_from_the_company_folder_of_the_documents_bucket(self, bucket: LocalDocumentsBucket) -> None:
    assert await bookkeeping.upload_documents_bucket_object(row()["storage_path"], PDF_BYTES, "application/pdf", upsert=False) is None
    blob, error = await download_underlag(row(), COMPANY)
    assert error is None
    assert blob == PDF_BYTES

  @pytest.mark.parametrize(
    "overrides",
    [
      pytest.param({"storage_path": "documents/company-2/reconciliation/manual_2350/2026-12-31/x.pdf"}, id="another company folder"),
      pytest.param({"storage_path": f"documents/{USER}/1767000000000_x.pdf"}, id="a legacy uploader key"),
      pytest.param({"storage_path": f"documents/{COMPANY}/../company-2/x.pdf"}, id="a key that leaves the company folder"),
      pytest.param({"storage_bucket": "sie-files", "storage_path": f"documents/{COMPANY}/reconciliation/x.pdf"}, id="another bucket"),
    ],
  )
  async def test_reads_nothing_for_a_row_naming(self, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str]) -> None:
    downloads = Recorder(None)
    monkeypatch.setattr(bookkeeping, "download_documents_bucket_object", downloads)
    blob, error = await download_underlag(row(**overrides), COMPANY)
    assert blob is None
    assert isinstance(error, Exception)
    assert downloads.calls == []
