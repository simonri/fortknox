"""Port of src/extensions/general/cloud-backup/lib/__tests__/google-drive.test.ts, plus google-provider.ts's own steps (the
folder pair, in place or new), which sync.test.ts reached there."""

import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from api.backup.cloud_provider import CloudScopeMissingError, CloudTarget, PreparedTarget
from api.backup.google_drive import DriveFileGoneError, FileMeta, ensure_folder, get_file_meta, update_file, upload_file
from api.backup.google_provider import google_drive_provider
from api.backup.types import CloudConnection
from api.tests.import_export.backup_wire import File, Wire, answer

pytestmark = pytest.mark.asyncio

CHUNK = 8 * 1024 * 1024
SESSION = "https://upload.session/xyz"


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  return Wire(monkeypatch)


def init() -> httpx.Response:
  return httpx.Response(200, headers={"Location": SESSION})


def stored_to(last_byte: int) -> httpx.Response:
  return httpx.Response(308, headers={"Range": f"bytes=0-{last_byte}"})


def md5(data: bytes) -> str:
  return hashlib.md5(data, usedforsecurity=False).hexdigest()


def done(data: bytes, file_id: str = "f-1", name: str = "a.zip") -> httpx.Response:
  return answer({"id": file_id, "name": name, "md5Checksum": md5(data)})


def pattern(size: int) -> bytes:
  return (bytes(range(251)) * (size // 251 + 1))[:size]


class TestEnsureFolder:
  async def test_takes_the_folder_that_is_there(self, wire: Wire) -> None:
    wire.answers(answer({"files": [{"id": "folder-1", "name": "gnubok"}]}))
    assert (await ensure_folder("at", "gnubok", None)).id == "folder-1"
    (url,) = wire.urls()
    assert "/files?q=" in url
    assert "name = 'gnubok' and 'root' in parents and trashed = false" in unquote(url)
    assert wire.headers("Authorization") == ["Bearer at"]

  async def test_makes_one_when_there_is_none(self, wire: Wire) -> None:
    wire.answers(answer({"files": []}), answer({"id": "new-id", "name": "Åkeri AB"}))
    assert (await ensure_folder("at", "Åkeri AB", "root-id")).id == "new-id"
    made = wire.requests[1]
    assert (made.method, made.headers["Content-Type"]) == ("POST", "application/json")
    assert json.loads(made.content) == {"name": "Åkeri AB", "mimeType": "application/vnd.google-apps.folder", "parents": ["root-id"]}

  async def test_a_folder_in_the_drives_root_names_no_parent(self, wire: Wire) -> None:
    wire.answers(answer({"files": []}), answer({"id": "new-id", "name": "gnubok"}))
    await ensure_folder("at", "gnubok", None)
    assert "parents" not in json.loads(wire.requests[1].content)

  async def test_escapes_quotes_in_the_name_and_looks_under_the_parent(self, wire: Wire) -> None:
    wire.answers(answer({"files": [{"id": "x", "name": "Kalle's"}]}))
    await ensure_folder("at", "Kalle's", "parent-id")
    url = unquote(wire.urls()[0])
    assert "name = 'Kalle\\'s'" in url
    assert "'parent-id' in parents" in url


class TestUpload:
  async def test_starts_a_session_with_the_metadata_then_sends_the_bytes(self, wire: Wire) -> None:
    data = b"\1\2\3\4\5"
    link = "https://drive.google.com/file/d/file-123/view"
    wire.answers(init(), answer({"id": "file-123", "name": "arkiv.zip", "size": "2048", "webViewLink": link, "md5Checksum": md5(data)}))
    result = await upload_file("access-tok", "folder-1", "arkiv.zip", File(data))
    assert (result.id, result.size_bytes, result.md5_checksum, result.web_view_link) == ("file-123", 2048, md5(data), link)
    start, sent = wire.requests
    assert (start.method, start.url.params["uploadType"]) == ("POST", "resumable")
    assert start.headers["Authorization"] == "Bearer access-tok"
    assert start.headers["X-Upload-Content-Type"] == "application/zip"
    # The length is known only once the file has been read.
    assert "X-Upload-Content-Length" not in start.headers
    assert json.loads(start.content) == {"name": "arkiv.zip", "parents": ["folder-1"]}
    assert (str(sent.url), sent.method, sent.content) == (SESSION, "PUT", data)
    assert (sent.headers["Content-Range"], sent.headers["Content-Length"]) == ("bytes 0-4/5", "5")

  async def test_a_large_file_goes_in_chunks_from_308_to_308(self, wire: Wire) -> None:
    data = pattern(CHUNK + 10)
    wire.answers(init(), stored_to(CHUNK - 1), done(data))
    # Read in 3 MB parts: the chunks are cut from the stream, not from its parts.
    assert (await upload_file("at", "folder", "big.zip", File(data, 3 * 1024 * 1024))).id == "f-1"
    # Only the request that ends the file names its length.
    assert wire.headers("Content-Range")[1:] == [f"bytes 0-{CHUNK - 1}/*", f"bytes {CHUNK}-{CHUNK + 9}/{CHUNK + 10}"]
    assert b"".join(request.content for request in wire.requests[1:]) == data

  async def test_sends_the_rest_of_a_chunk_that_drive_stored_in_part(self, wire: Wire) -> None:
    part = 256 * 1024
    data = pattern(CHUNK + 10)
    wire.answers(init(), stored_to(part - 1), stored_to(CHUNK - 1), done(data))
    assert (await upload_file("at", "folder", "big.zip", File(data))).id == "f-1"
    assert wire.headers("Content-Range")[2:] == [f"bytes {part}-{CHUNK - 1}/*", f"bytes {CHUNK}-{CHUNK + 9}/{CHUNK + 10}"]
    assert wire.requests[2].content == data[part:CHUNK]

  async def test_a_308_without_a_range_took_the_whole_request(self, wire: Wire) -> None:
    data = pattern(CHUNK + 10)
    wire.answers(init(), httpx.Response(308), done(data))
    await upload_file("at", "folder", "big.zip", File(data))
    assert wire.requests[2].content == data[CHUNK:]

  async def test_fails_when_the_session_lost_an_earlier_chunk(self, wire: Wire) -> None:
    file = File(b"\0" * (CHUNK + 10))
    wire.answers(init(), stored_to(CHUNK - 1), stored_to(99))
    with pytest.raises(RuntimeError, match="outside the chunk"):
      await upload_file("at", "folder", "big.zip", file)
    assert file.closed == 1

  async def test_gives_up_on_a_session_that_stops_taking_bytes(self, wire: Wire) -> None:
    wire.answers(init(), *[stored_to(1) for _ in range(4)])
    with pytest.raises(RuntimeError, match="no progress at byte 2"):
      await upload_file("at", "folder", "a.zip", File(b"\1\2\3\4\5"))
    assert len(wire.requests) == 5

  async def test_fails_when_drive_ends_the_file_before_its_last_byte(self, wire: Wire) -> None:
    wire.answers(init(), done(b""))
    with pytest.raises(RuntimeError, match="before the end of the file"):
      await upload_file("at", "folder", "big.zip", File(b"\0" * (CHUNK + 10)))

  async def test_an_empty_file_is_one_request_that_names_its_length(self, wire: Wire) -> None:
    wire.answers(init(), answer({"id": "f-0", "name": "tom.txt", "size": "0"}))
    result = await upload_file("at", "folder", "tom.txt", File(b""))
    assert (result.id, result.size_bytes) == ("f-0", 0)
    assert wire.headers("Content-Range")[1:] == ["bytes */0"]

  @pytest.mark.parametrize("failure", [httpx.Response(502, text="flaky"), httpx.ConnectError("reset")])
  async def test_a_chunk_is_tried_again_on_a_passing_failure(self, wire: Wire, failure: Any) -> None:
    wire.answers(init(), failure, done(b"\7\7"))
    assert (await upload_file("at", "folder", "a.zip", File(b"\7\7"))).id == "f-1"
    assert len(wire.requests) == 3

  async def test_a_chunk_that_keeps_failing_ends_the_upload(self, wire: Wire) -> None:
    wire.answers(init(), *[httpx.Response(503) for _ in range(3)])
    with pytest.raises(RuntimeError, match="Drive chunk upload 503"):
      await upload_file("at", "folder", "a.zip", File(b"\7\7"))

  async def test_releases_a_5xx_answer_before_the_chunk_goes_again(self, wire: Wire) -> None:
    class Body(httpx.AsyncByteStream):
      closed_before: int | None = None

      async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"flaky"

      async def aclose(self) -> None:
        self.closed_before = self.closed_before or len(wire.requests)

    body = Body()
    wire.answers(init(), httpx.Response(503, stream=body), done(b"\7\7"))
    await upload_file("at", "folder", "a.zip", File(b"\7\7"))
    # After the start and the failed chunk, before the third request.
    assert body.closed_before == 2

  async def test_a_refused_start_carries_drives_answer(self, wire: Wire) -> None:
    wire.answers(httpx.Response(403, text="quota exceeded"))
    with pytest.raises(RuntimeError, match="Drive upload init 403: quota exceeded"):
      await upload_file("at", "folder", "a.zip", File(b"\0"))

  async def test_a_refused_chunk_carries_drives_answer(self, wire: Wire) -> None:
    wire.answers(init(), httpx.Response(400, text="bad range"))
    with pytest.raises(RuntimeError, match="Drive upload failed: 400 bad range"):
      await upload_file("at", "folder", "a.zip", File(b"\0"))

  async def test_the_upload_runs_once_more_on_a_checksum_mismatch(self, wire: Wire) -> None:
    file = File(b"\1\2\3\4\5")
    wire.answers(init(), answer({"id": "f-1", "name": "a.zip", "md5Checksum": "corrupted"}), init(), done(file.data, "f-2"))
    assert (await upload_file("at", "folder", "a.zip", file)).id == "f-2"
    assert (len(wire.requests), file.reads) == (4, 2)
    assert wire.requests[3].content == file.data

  async def test_fails_after_two_checksum_mismatches(self, wire: Wire) -> None:
    corrupted = {"id": "f-1", "name": "a.zip", "md5Checksum": "corrupted"}
    wire.answers(init(), answer(corrupted), init(), answer(corrupted))
    with pytest.raises(RuntimeError, match="checksum mismatch"):
      await upload_file("at", "folder", "a.zip", File(b"\x09"))

  async def test_trusts_the_upload_when_drive_gives_no_checksum(self, wire: Wire) -> None:
    wire.answers(init(), answer({"id": "f-1", "name": "a.zip"}))
    result = await upload_file("at", "folder", "a.zip", File(b"\x09"))
    assert (result.id, result.md5_checksum, result.size_bytes) == ("f-1", None, 1)
    assert result.web_view_link == "https://drive.google.com/file/d/f-1/view"


class TestUpdate:
  async def test_patches_the_file_and_sends_the_new_content(self, wire: Wire) -> None:
    data = b"\4\5\6"
    wire.answers(init(), done(data, "file-9", "Arkiv 2024.zip"))
    assert (await update_file("at", "file-9", File(data))).id == "file-9"
    start = wire.requests[0]
    assert "/file-9?uploadType=resumable" in str(start.url)
    # The content only: no metadata.
    assert (start.method, start.content) == ("PATCH", b"")

  async def test_says_when_the_file_is_gone(self, wire: Wire) -> None:
    wire.answers(httpx.Response(404, text="not found"))
    with pytest.raises(DriveFileGoneError):
      await update_file("at", "gone-id", File(b"\1"))


class TestFileMeta:
  async def test_says_whether_it_is_trashed(self, wire: Wire) -> None:
    wire.answers(answer({"id": "f-1", "name": "gnubok", "trashed": True}))
    assert await get_file_meta("at", "f-1") == FileMeta("f-1", "gnubok", trashed=True)
    assert wire.urls() == ["https://www.googleapis.com/drive/v3/files/f-1?fields=id,name,trashed"]

  async def test_is_not_trashed_when_drive_says_nothing(self, wire: Wire) -> None:
    wire.answers(answer({"id": "f-1", "name": "gnubok"}))
    assert await get_file_meta("at", "f-1") == FileMeta("f-1", "gnubok", trashed=False)

  async def test_is_nothing_on_a_404(self, wire: Wire) -> None:
    wire.answers(httpx.Response(404, text="not found"))
    assert await get_file_meta("at", "gone") is None

  async def test_fails_on_any_other_error(self, wire: Wire) -> None:
    wire.answers(httpx.Response(500, text="server error"))
    with pytest.raises(RuntimeError, match="Drive API 500: server error"):
      await get_file_meta("at", "f-1")


def insufficient_scope() -> httpx.Response:
  """What production got every night for a grant with the Drive box unticked."""
  error = {
    "code": 403,
    "message": "Request had insufficient authentication scopes.",
    "errors": [{"message": "Insufficient Permission", "domain": "global", "reason": "insufficientPermissions"}],
    "status": "PERMISSION_DENIED",
    "details": [
      {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "domain": "googleapis.com"},
    ],
  }
  challenge = 'Bearer realm="https://accounts.google.com/", error="insufficient_scope", scope="https://www.googleapis.com/auth/drive.file"'
  return httpx.Response(403, json={"error": error}, headers={"WWW-Authenticate": challenge})


class TestAGrantWithoutTheDriveScope:
  async def test_fails_the_folder_lookup(self, wire: Wire) -> None:
    wire.answers(insufficient_scope())
    with pytest.raises(CloudScopeMissingError, match="403"):
      await ensure_folder("at", "gnubok", None)

  async def test_fails_the_check_of_a_stored_folder(self, wire: Wire) -> None:
    wire.answers(insufficient_scope())
    with pytest.raises(CloudScopeMissingError):
      await get_file_meta("at", "f-1")

  async def test_fails_an_upload_at_its_start(self, wire: Wire) -> None:
    wire.answers(insufficient_scope())
    with pytest.raises(CloudScopeMissingError):
      await upload_file("at", "folder-1", "Arkiv 2024.zip", File(b"\0" * 4))

  @pytest.mark.parametrize(
    "refusal",
    [
      httpx.Response(403, text="{}", headers={"WWW-Authenticate": 'Bearer error="insufficient_scope"'}),
      httpx.Response(403, text='{"reason":"ACCESS_TOKEN_SCOPE_INSUFFICIENT"}'),
      httpx.Response(403, text="Request had insufficient authentication scopes."),
    ],
  )
  async def test_each_sign_of_it_is_enough(self, wire: Wire, refusal: httpx.Response) -> None:
    wire.answers(refusal)
    with pytest.raises(CloudScopeMissingError):
      await get_file_meta("at", "f-1")

  async def test_a_403_about_one_file_is_an_ordinary_failure(self, wire: Wire) -> None:
    message = "The user does not have sufficient permissions for file f-1."
    wire.answers(answer({"error": {"code": 403, "message": message, "errors": [{"reason": "insufficientFilePermissions"}]}}, 403))
    with pytest.raises(RuntimeError, match="Drive API 403"):
      await get_file_meta("at", "f-1")

  async def test_another_status_is_never_a_reconnect(self, wire: Wire) -> None:
    wire.answers(httpx.Response(500, text="Request had insufficient authentication scopes."))
    with pytest.raises(RuntimeError, match="Drive API 500"):
      await get_file_meta("at", "f-1")


def found(folder_id: str, trashed: bool = False) -> httpx.Response:
  return answer({"id": folder_id, "name": folder_id, "trashed": trashed})


class TestProvider:
  async def prepare(self, root: str | None, company: str | None) -> PreparedTarget:
    connection: CloudConnection = {
      "refresh_token_encrypted": "enc",
      "account_email": "user@example.com",
      "connected_at": "2026-01-01T00:00:00.000Z",
      "root_folder_id": root,
      "company_folder_id": company,
    }
    return await google_drive_provider.prepare_target(access_token="at", connection=connection, company_label="Testbolag AB (556000-0000)")

  async def test_a_new_connection_gets_the_folder_pair(self, wire: Wire) -> None:
    wire.answers(answer({"files": []}), answer({"id": "r", "name": "gnubok"}), answer({"files": []}), answer({"id": "c", "name": "Testbolag"}))
    prepared = await self.prepare(None, None)
    assert prepared.target == CloudTarget("c", "https://drive.google.com/drive/folders/c")
    assert prepared.connection_patch == {"root_folder_id": "r", "company_folder_id": "c"}
    assert json.loads(wire.requests[1].content)["name"] == "gnubok"
    company = json.loads(wire.requests[3].content)
    assert (company["name"], company["parents"]) == ("Testbolag AB (556000-0000)", ["r"])

  async def test_a_live_company_folder_is_used_without_asking_for_the_root(self, wire: Wire) -> None:
    wire.answers(found("c"))
    prepared = await self.prepare("r", "c")
    assert (prepared.target.folder_id, prepared.connection_patch, len(wire.requests)) == ("c", None, 1)

  async def test_a_trashed_company_folder_is_made_again_in_a_live_root(self, wire: Wire) -> None:
    wire.answers(found("c", trashed=True), found("r"), answer({"files": [{"id": "c2", "name": "Testbolag"}]}))
    prepared = await self.prepare("r", "c")
    assert prepared.connection_patch == {"root_folder_id": "r", "company_folder_id": "c2"}

  async def test_a_trashed_root_is_made_again_too(self, wire: Wire) -> None:
    wire.answers(httpx.Response(404), found("r", trashed=True), answer({"files": [{"id": "r2", "name": "g"}]}), answer({"files": [{"id": "c2", "name": "T"}]}))
    prepared = await self.prepare("r", "c")
    assert prepared.connection_patch == {"root_folder_id": "r2", "company_folder_id": "c2"}
    assert "'r2' in parents" in unquote(wire.urls()[3])

  async def put(self, previous_id: str | None) -> str:
    target = CloudTarget("folder-1", "link")
    stored = await google_drive_provider.put_file(
      access_token="at", target=target, name="LÄSMIG.txt", data=File(b"hej"), content_type="text/plain", previous_id=previous_id
    )
    assert (stored.name, stored.size_bytes) == ("a.zip", 3)
    return stored.id

  async def test_a_known_file_is_updated_in_place(self, wire: Wire) -> None:
    wire.answers(init(), done(b"hej", "known"))
    assert await self.put("known") == "known"
    assert [request.method for request in wire.requests] == ["PATCH", "PUT"]
    assert wire.requests[0].headers["X-Upload-Content-Type"] == "text/plain"

  async def test_a_file_the_person_deleted_is_made_again(self, wire: Wire) -> None:
    wire.answers(httpx.Response(404), init(), done(b"hej", "new"))
    assert await self.put("gone") == "new"
    assert json.loads(wire.requests[1].content) == {"name": "LÄSMIG.txt", "parents": ["folder-1"]}

  async def test_another_failure_of_the_update_makes_no_second_file(self, wire: Wire) -> None:
    wire.answers(httpx.Response(500, text="down"))
    with pytest.raises(RuntimeError, match="500"):
      await self.put("known")

  async def test_a_file_never_stored_is_new(self, wire: Wire) -> None:
    wire.answers(init(), done(b"hej", "new"))
    assert await self.put(None) == "new"
    assert wire.requests[0].method == "POST"
