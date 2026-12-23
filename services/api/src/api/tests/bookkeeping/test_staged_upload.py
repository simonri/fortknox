"""Port of src/lib/core/documents/__tests__/staged-upload.test.ts (5 cases), over the in-memory documents bucket."""

from io import BytesIO
from typing import Any

import pytest
from api.bookkeeping.documents_bucket import StoredBlob
from api.bookkeeping.staged_upload import UploadedFile, UploadedFileResult, read_uploaded_file
from api.tests.bookkeeping.documents_fakes import FakeBucket, bucket_fixture  # noqa: F401
from starlette.datastructures import FormData, Headers, UploadFile

pytestmark = pytest.mark.asyncio

UPLOAD_ID = "33333333-3333-4333-8333-333333333333"
PENDING_KEY = f"documents/company-1/user-1/pending/{UPLOAD_ID}_faktura.pdf"
STAGED = {"upload_id": UPLOAD_ID, "file_name": "faktura.pdf", "mime_type": "application/pdf"}
NO_FILE = UploadedFileResult(ok=False, code="DOC_UPLOAD_NO_FILE")


async def read(fields: dict[str, Any]) -> UploadedFileResult:
  return await read_uploaded_file(FormData(fields), "company-1", "user-1")


class TestReadUploadedFile:
  async def test_returns_an_inline_file_as_it_is_without_touching_storage(self, bucket: FakeBucket) -> None:
    file = UploadFile(BytesIO(b"%PDF-1.4"), filename="kvitto.pdf", headers=Headers({"content-type": "application/pdf"}))
    assert await read({"file": file}) == UploadedFileResult(ok=True, file=UploadedFile("kvitto.pdf", b"%PDF-1.4", "application/pdf"))
    assert dict(bucket.calls) == {}

  @pytest.mark.parametrize(
    ("sent", "expected"),
    [("Application/PDF", "application/pdf"), ("application/pdf\u00e9", ""), (None, "text/plain")],
    ids=["upper case", "not ASCII", "no type"],
  )
  async def test_an_inline_files_type_is_the_one_a_file_object_carries(self, bucket: FakeBucket, sent: str | None, expected: str) -> None:
    headers = Headers({} if sent is None else {"content-type": sent})
    result = await read({"file": UploadFile(BytesIO(b"%PDF-1.4"), filename="kvitto.pdf", headers=headers)})
    assert result.file is not None and result.file.type == expected

  async def test_a_staged_files_type_is_lower_cased(self, bucket: FakeBucket) -> None:
    bucket.objects[PENDING_KEY] = StoredBlob(b"%PDF-1.4", "application/octet-stream")
    result = await read({**STAGED, "mime_type": "Application/PDF"})
    assert result.file is not None and result.file.type == "application/pdf"

  async def test_answers_doc_upload_no_file_when_neither_a_file_nor_a_valid_reference_is_sent(self, bucket: FakeBucket) -> None:
    assert await read({}) == NO_FILE
    assert await read({"upload_id": "not-a-uuid", "file_name": "x.pdf"}) == NO_FILE
    assert dict(bucket.calls) == {}

  @pytest.mark.parametrize(
    "fields",
    [
      {"upload_id": "33333333-3333-0333-8333-333333333333"},
      {"file_name": "  "},
      {"file_name": "x" * 256},
      {"mime_type": "x" * 121},
    ],
    ids=["not an RFC uuid", "a blank name", "a name over 255", "a type over 120"],
  )
  async def test_a_reference_outside_the_schema_is_no_file(self, bucket: FakeBucket, fields: dict[str, str]) -> None:
    assert await read({**STAGED, **fields}) == NO_FILE
    assert dict(bucket.calls) == {}

  async def test_reads_a_staged_object_from_the_callers_own_pending_key_and_removes_it(self, bucket: FakeBucket) -> None:
    bucket.objects[PENDING_KEY] = StoredBlob(b"%PDF-1.4 staged", "application/octet-stream")
    assert await read(STAGED) == UploadedFileResult(ok=True, file=UploadedFile("faktura.pdf", b"%PDF-1.4 staged", "application/pdf"))
    assert bucket.calls["download"] == [PENDING_KEY]
    assert bucket.calls["remove"] == [[PENDING_KEY]]
    assert bucket.objects == {}

  async def test_keys_the_object_on_the_sessions_company_and_user_never_on_anything_the_form_says(self, bucket: FakeBucket) -> None:
    await read({**STAGED, "company_id": "other"})
    assert bucket.calls["download"] == [PENDING_KEY]

  async def test_answers_document_upload_not_found_when_the_put_never_landed_or_the_reservation_expired(self, bucket: FakeBucket) -> None:
    assert await read(STAGED) == UploadedFileResult(ok=False, code="DOCUMENT_UPLOAD_NOT_FOUND")
    assert bucket.calls["remove"] == []
