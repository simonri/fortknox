"""The SIE intake: where an upload and a provider migration's fetch leave a file, and the only place the import reads one
back from by path (src/lib/import/__tests__/sie-intake.test.ts)."""

import hashlib
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote, urlsplit

import httpx
import pytest
from api.bookkeeping.documents_bucket import sign_object_token
from api.common.file_storage import LocalFileStorage, file_storage
from api.sie import intake, intake_storage
from api.sie.import_jobs import SIEIntakeNotFoundError, SIEIntakePathError, SIEJobValidationError
from api.sie.intake import SIEArchiveUnavailableError, archive_sie_intake_text, is_sie_intake_path, read_sie_intake_file

SIE = '#FLAGGA 0\n#SIETYP 4\n#FNAMN "Bolaget AB"\n#KONTO 1930 "Företagskonto"\n'
FILE = "0f8fad5b-d9cb-469f-a165-70867728950e.se"
OWN = f"company-1/sie-intake/{FILE}"
TRAVERSAL = f"company-1/sie-intake/../../company-2/sie-intake/{FILE}"
NO_WAIT = (0, 0)


class Bucket:
  """The sie-files bucket in memory; `fail` makes the next uploads raise, after keeping the file when `kept`."""

  def __init__(self) -> None:
    self.files: dict[str, bytes] = {}
    self.uploads = self.downloads = self.fail = 0
    self.kept = False

  async def put(self, key: str, content: bytes, content_type: str) -> None:
    self.uploads += 1
    failing = self.uploads <= self.fail
    if not failing or self.kept:
      self.files[key] = content
    if failing:
      raise TimeoutError("timeout")

  async def get(self, key: str) -> bytes | None:
    self.downloads += 1
    return self.files.get(key)


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Bucket:
  bucket = Bucket()
  opened: Callable[[], Any] = lambda: bucket  # noqa: E731
  monkeypatch.setattr(intake, "file_storage", opened)
  return bucket


@pytest.mark.parametrize(
  ("company", "path", "own"),
  [
    ("company-1", OWN, True),
    ("company-2", OWN, False),
    ("company-1", TRAVERSAL, False),
    ("company-1", f"company-1/sie-jobs/{FILE}", False),
    ("company-1", f"company-1/sie-intake/x/{FILE}", False),
    ("company-1", f"/{OWN}", False),
  ],
)
def test_only_the_active_companys_intake_shape_is_a_path(company: str, path: str, own: bool) -> None:
  assert is_sie_intake_path(company, path) is own


@pytest.mark.asyncio
class TestRead:
  async def test_reads_the_companys_own_file(self, bucket: Bucket) -> None:
    bucket.files[f"sie-files/{OWN}"] = SIE.encode()
    file = await read_sie_intake_file("company-1", OWN, "migration-sie-2026.se")
    assert (file.name, file.content.decode()) == ("migration-sie-2026.se", SIE)

  @pytest.mark.parametrize("path", [OWN.replace("company-1", "company-2"), TRAVERSAL])
  async def test_refuses_another_companys_path_without_asking_storage(self, bucket: Bucket, path: str) -> None:
    bucket.files[f"sie-files/{path}"] = SIE.encode()
    with pytest.raises(SIEIntakePathError) as refused:
      await read_sie_intake_file("company-1", path, "export.se")
    assert isinstance(refused.value, SIEJobValidationError)
    assert bucket.downloads == 0

  async def test_answers_a_path_without_a_file_as_not_found(self, bucket: Bucket) -> None:
    with pytest.raises(SIEIntakeNotFoundError, match="hittades inte"):
      await read_sie_intake_file("company-1", OWN, "export.se")

  @pytest.mark.parametrize("filename", ["export.exe", "export"])
  async def test_refuses_a_name_that_is_no_sie_files(self, bucket: Bucket, filename: str) -> None:
    bucket.files[f"sie-files/{OWN}"] = SIE.encode()
    with pytest.raises(SIEJobValidationError) as refused:
      await read_sie_intake_file("company-1", OWN, filename)
    assert not isinstance(refused.value, SIEIntakePathError)

  @pytest.mark.parametrize("filename", ["export.se", "EXPORT.SIE", "lon.si"])
  async def test_takes_every_extension_of_the_shared_list(self, bucket: Bucket, filename: str) -> None:
    bucket.files[f"sie-files/{OWN}"] = SIE.encode()
    assert (await read_sie_intake_file("company-1", OWN, filename)).name == filename


@pytest.mark.asyncio
class TestArchive:
  async def test_writes_to_a_path_named_by_the_content_that_the_read_accepts(self, bucket: Bucket) -> None:
    archived = await archive_sie_intake_text("company-1", SIE)
    digest = hashlib.sha256(SIE.encode()).hexdigest()
    assert archived.path == f"company-1/sie-intake/{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}.se"
    assert archived.bytes == len(SIE.encode())
    assert (await read_sie_intake_file("company-1", archived.path, "export.se")).content.decode() == SIE

  async def test_reuses_the_object_of_an_export_fetched_again(self, bucket: Bucket) -> None:
    first, second = await archive_sie_intake_text("company-1", SIE), await archive_sie_intake_text("company-1", SIE)
    assert first.path == second.path
    assert (len(bucket.files), bucket.uploads) == (1, 1)

  async def test_refuses_a_different_object_at_the_path_without_retrying(self, bucket: Bucket) -> None:
    """The TS uploaded, was refused by the write-once bucket and then compared; here the object is compared first."""
    path = (await archive_sie_intake_text("company-1", SIE)).path
    bucket.files[f"sie-files/{path}"] = b"#FLAGGA 0\n"
    with pytest.raises(RuntimeError, match="kunde inte arkiveras"):
      await archive_sie_intake_text("company-1", SIE, retry_delays=NO_WAIT)
    assert bucket.files[f"sie-files/{path}"] == b"#FLAGGA 0\n"
    assert bucket.uploads == 1

  async def test_uploads_again_when_storage_stored_nothing(self, bucket: Bucket) -> None:
    """PH 193: one timeout failed a whole migration whose fetch had worked."""
    bucket.fail = 1
    archived = await archive_sie_intake_text("company-1", SIE, retry_delays=NO_WAIT)
    assert bucket.uploads == 2
    assert bucket.files[f"sie-files/{archived.path}"] == SIE.encode()

  async def test_takes_the_object_of_an_upload_that_was_kept_but_not_answered(self, bucket: Bucket) -> None:
    bucket.fail, bucket.kept = 1, True
    archived = await archive_sie_intake_text("company-1", SIE, retry_delays=NO_WAIT)
    assert bucket.uploads == 1
    assert bucket.files[f"sie-files/{archived.path}"] == SIE.encode()

  async def test_gives_up_as_a_transient_failure_when_storage_keeps_storing_nothing(self, bucket: Bucket) -> None:
    bucket.fail = 99
    with pytest.raises(SIEArchiveUnavailableError):
      await archive_sie_intake_text("company-1", SIE, retry_delays=NO_WAIT)
    assert (bucket.uploads, bucket.files) == (3, {})

  async def test_refuses_an_empty_file_without_writing(self, bucket: Bucket) -> None:
    with pytest.raises(SIEJobValidationError):
      await archive_sie_intake_text("company-1", "")
    assert bucket.uploads == 0


@pytest.mark.asyncio
class TestJobSource:
  """readSIEJobSource (sie-jobs.ts): the file a job was submitted with, or nothing."""

  async def read(self, content: bytes | None, digest: str | None = None, path: str | None = None) -> str:
    digest = digest or hashlib.sha256(SIE.encode()).hexdigest()
    key = f"company-1/sie-jobs/{digest}.se"
    if content is not None:
      await file_storage().put(f"sie-files/{key}", content, "text/plain")
    return await intake.read_sie_job_source({"company_id": "company-1", "file_hash": digest, "file_storage_path": path or key})

  async def test_reads_the_archived_file(self) -> None:
    assert await self.read(SIE.encode()) == SIE

  async def test_refuses_another_path_a_changed_file_and_a_missing_one(self) -> None:
    with pytest.raises(SIEJobValidationError, match="arkivlänk"):
      await self.read(None, path="company-2/sie-jobs/x.se")
    with pytest.raises(SIEJobValidationError, match="har ändrats"):
      await self.read(b"#FLAGGA 1\n")
    with pytest.raises(RuntimeError, match="kunde inte läsas"):
      await self.read(None, digest="b" * 64)


@pytest.mark.asyncio
class TestArchivedFileUrls:
  """createSignedUrl on the sie-files bucket, and the route its URL opens."""

  KEY = "company-1/sie-originals/bok åäö.se"

  @pytest.fixture(autouse=True)
  def storage(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LocalFileStorage:
    storage = LocalFileStorage(tmp_path)
    monkeypatch.setattr(intake_storage, "file_storage", lambda: storage)
    return storage

  async def signed(self, storage: LocalFileStorage, ttl: int = 60) -> str:
    await storage.put(f"sie-files/{self.KEY}", b"#FLAGGA 0", "text/plain")
    url, error = await intake_storage.sign_sie_files_url(self.KEY, ttl)
    assert error is None and url is not None
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"

  async def test_serves_the_archived_bytes_as_an_opaque_attachment(self, client: httpx.AsyncClient, storage: LocalFileStorage) -> None:
    url = await self.signed(storage)
    res = await client.get(url)
    assert (res.status_code, res.content, res.headers["content-type"]) == (200, b"#FLAGGA 0", "application/octet-stream")
    assert res.headers["content-disposition"].startswith("attachment")
    assert res.headers["x-content-type-options"] == "nosniff"
    named = await client.get(f"{url}&download=original.se")
    assert "original.se" in named.headers["content-disposition"]
    head = await client.head(url)
    assert (head.status_code, head.content) == (200, b"")

  async def test_refuses_another_file_an_expired_link_and_a_token_of_another_operation(self, client: httpx.AsyncClient, storage: LocalFileStorage) -> None:
    url = await self.signed(storage)
    token = url.partition("?")[2]
    route = "/storage/v1/object/sign/sie-files"
    assert (await client.get(f"{route}/company-2/sie-originals/x.se?{token}")).status_code == 400
    assert (await client.get(url.partition("?")[0])).status_code == 400
    assert (await client.get(await self.signed(storage, ttl=-1))).status_code == 400
    for operation in ("download", "upload:sie-files"):
      foreign = sign_object_token(operation, self.KEY, int(time.time()) + 60)
      assert (await client.get(f"{route}/{quote(self.KEY)}?token={foreign}")).status_code == 400

  async def test_signs_and_reads_no_missing_file(self, client: httpx.AsyncClient, storage: LocalFileStorage) -> None:
    assert await intake_storage.sign_sie_files_url("company-1/sie-originals/none.se", 60) == (None, "Object not found")
    assert await intake_storage.download_sie_file("company-1/sie-originals/none.se") == (None, "Object not found")
    url = await self.signed(storage)
    assert await intake_storage.download_sie_file(self.KEY) == (b"#FLAGGA 0", None)
    await storage.delete(f"sie-files/{self.KEY}")
    assert (await client.get(url)).status_code == 404

  async def test_a_storage_failure_is_answered_not_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = AsyncMock()
    broken.get.side_effect = OSError("bucket unreachable")
    monkeypatch.setattr(intake_storage, "file_storage", lambda: broken)
    assert await intake_storage.download_sie_file(self.KEY) == (None, "bucket unreachable")
    assert await intake_storage.sign_sie_files_url(self.KEY, 60) == (None, "bucket unreachable")
