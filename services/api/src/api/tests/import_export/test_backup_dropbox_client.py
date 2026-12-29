"""Port of src/extensions/general/cloud-backup/lib/__tests__/dropbox-client.test.ts."""

import hashlib
import json
from typing import Any

import httpx
import pytest
from api.backup.dropbox_client import ascii_json, dropbox_content_hash, sanitize_dropbox_name, upload_dropbox_file
from api.tests.import_export.backup_wire import File, Wire, answer

CHUNK = 8 * 1024 * 1024
BLOCK = 4 * 1024 * 1024


def expected_hash(data: bytes) -> str:
  """Dropbox's content_hash, computed apart from the implementation."""
  digests = [hashlib.sha256(data[at : at + BLOCK]).digest() for at in range(0, len(data), BLOCK)]
  return hashlib.sha256(b"".join(digests)).hexdigest()


def stored(data: bytes, path: str = "/x.zip", content_hash: str | None = None) -> httpx.Response:
  return answer({"name": path.split("/")[-1], "path_display": path, "size": len(data), "content_hash": content_hash or expected_hash(data)})


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  return Wire(monkeypatch)


def args(wire: Wire) -> list[Any]:
  return [json.loads(arg or "null") for arg in wire.headers("Dropbox-API-Arg")]


def endpoints(wire: Wire) -> list[str]:
  return [url.removeprefix("https://content.dropboxapi.com/2") for url in wire.urls()]


class TestContentHash:
  def test_matches_the_block_wise_definition_for_several_blocks(self) -> None:
    data = b"\3" * (9 * 1024 * 1024)
    assert dropbox_content_hash(data) == expected_hash(data)

  def test_an_empty_file_is_the_hash_of_nothing(self) -> None:
    assert dropbox_content_hash(b"") == hashlib.sha256(b"").hexdigest()


class TestAsciiJson:
  def test_escapes_swedish_characters_so_the_header_stays_ascii(self) -> None:
    encoded = ascii_json({"path": "/Bolag/LÄSMIG.txt"})
    assert encoded == '{"path":"/Bolag/L\\u00c4SMIG.txt"}'
    assert json.loads(encoded) == {"path": "/Bolag/LÄSMIG.txt"}

  def test_escapes_an_astral_character_as_its_surrogate_pair(self) -> None:
    encoded = ascii_json({"n": "🚀"})
    assert "\\ud83d\\ude80" in encoded
    assert json.loads(encoded) == {"n": "🚀"}


class TestSanitizeName:
  @pytest.mark.parametrize(
    ("name", "component"),
    [
      ("Bolaget AB / Filial: X?", "Bolaget AB - Filial- X-"),
      ("a\\b", "a-b"),
      ("Firma AB. ", "Firma AB"),
      ("///", "---"),
      ("", "foretag"),
      ("Åkeri Ödmjuk AB", "Åkeri Ödmjuk AB"),
    ],
  )
  def test_makes_one_path_component(self, name: str, component: str) -> None:
    assert sanitize_dropbox_name(name) == component


@pytest.mark.asyncio
class TestUpload:
  async def test_a_file_that_fits_one_chunk_is_one_request(self, wire: Wire) -> None:
    data = b"\7" * 1024
    wire.answers(stored(data, "/Bolag/Grunddata.zip"))
    result = await upload_dropbox_file("token", "/Bolag/Grunddata.zip", File(data))
    assert wire.urls() == ["https://content.dropboxapi.com/2/files/upload"]
    assert args(wire) == [{"path": "/Bolag/Grunddata.zip", "mode": "overwrite", "mute": True, "autorename": False}]
    assert (wire.requests[0].method, wire.requests[0].content) == ("POST", data)
    assert wire.headers("Authorization") == ["Bearer token"]
    assert wire.headers("Content-Type") == ["application/octet-stream"]
    assert (result.path, result.name, result.size_bytes) == ("/Bolag/Grunddata.zip", "Grunddata.zip", 1024)

  async def test_a_large_file_is_a_session_of_start_append_and_finish(self, wire: Wire) -> None:
    data = bytes(range(251)) * (CHUNK * 2 // 251 + 1)
    data = data[: CHUNK * 2 + 10]
    wire.answers(answer({"session_id": "sess-1"}), answer({}), stored(data, "/Bolag/Arkiv 2024.zip"))
    # Read in 3 MB parts: the chunks are cut from the stream, not from its parts.
    result = await upload_dropbox_file("token", "/Bolag/Arkiv 2024.zip", File(data, 3 * 1024 * 1024))
    assert [len(request.content) for request in wire.requests] == [CHUNK, CHUNK, 10]
    assert b"".join(request.content for request in wire.requests) == data
    assert endpoints(wire) == ["/files/upload_session/start", "/files/upload_session/append_v2", "/files/upload_session/finish"]
    start, append, finish = args(wire)
    assert start == {"close": False}
    # A wrong offset cuts or repeats bytes of the archive without a word.
    assert append == {"cursor": {"session_id": "sess-1", "offset": CHUNK}, "close": False}
    assert finish["cursor"] == {"session_id": "sess-1", "offset": CHUNK * 2}
    assert finish["commit"] == {"path": "/Bolag/Arkiv 2024.zip", "mode": "overwrite", "mute": True, "autorename": False}
    assert result.size_bytes == len(data)

  async def test_an_exact_multiple_of_the_chunk_ends_on_its_last_full_chunk(self, wire: Wire) -> None:
    data = b"\7" * (CHUNK * 2)
    wire.answers(answer({"session_id": "sess-2"}), stored(data))
    result = await upload_dropbox_file("token", "/x.zip", File(data))
    assert endpoints(wire) == ["/files/upload_session/start", "/files/upload_session/finish"]
    assert len(wire.requests[1].content) == CHUNK
    assert args(wire)[1]["cursor"] == {"session_id": "sess-2", "offset": CHUNK}
    assert result.size_bytes == len(data)

  async def test_the_upload_runs_once_more_when_the_stored_hash_disagrees(self, wire: Wire) -> None:
    file = File(b"\7" * 512)
    wire.answers(stored(file.data, content_hash="wrong"), stored(file.data))
    result = await upload_dropbox_file("token", "/x.zip", file)
    assert result.content_hash == expected_hash(file.data)
    assert [request.content for request in wire.requests] == [file.data, file.data]
    assert file.reads == 2

  async def test_a_hash_that_never_agrees_fails_rather_than_record_a_corrupted_backup(self, wire: Wire) -> None:
    file = File(b"\7" * 512)
    wire.always(lambda: stored(file.data, content_hash="wrong"))
    with pytest.raises(RuntimeError, match="checksum mismatch"):
      await upload_dropbox_file("token", "/x.zip", file)
    assert len(wire.requests) == 2

  @pytest.mark.parametrize("failure", [httpx.Response(503, text="boom"), httpx.Response(429, text="slow"), httpx.ConnectError("reset")])
  async def test_a_passing_failure_is_tried_again(self, wire: Wire, failure: Any) -> None:
    data = b"\7" * 256
    wire.answers(failure, stored(data))
    assert (await upload_dropbox_file("token", "/x.zip", File(data))).size_bytes == 256
    assert len(wire.requests) == 2

  async def test_gives_up_after_three_tries(self, wire: Wire) -> None:
    wire.always(lambda: httpx.Response(503, text="boom"))
    file = File(b"\7" * 256)
    with pytest.raises(RuntimeError, match="Dropbox /files/upload failed: 503 boom"):
      await upload_dropbox_file("token", "/x.zip", file)
    assert (len(wire.requests), file.closed) == (3, 1)

  async def test_a_refusal_is_not_tried_again(self, wire: Wire) -> None:
    wire.always(lambda: httpx.Response(400, text='{"error_summary":"path/malformed_path/"}'))
    with pytest.raises(Exception, match="malformed_path"):
      await upload_dropbox_file("token", "/x.zip", File(b"\7" * 256))
    assert len(wire.requests) == 1

  async def test_a_swedish_path_reaches_the_wire(self, wire: Wire) -> None:
    wire.answers(answer({"name": "LÄSMIG.txt", "path_lower": "/bolag/läsmig.txt"}))
    result = await upload_dropbox_file("token", "/Bolag/LÄSMIG.txt", File(b"hej"))
    assert args(wire)[0]["path"] == "/Bolag/LÄSMIG.txt"
    # Without a hash or a size of Dropbox's, what was sent counts.
    assert (result.path, result.size_bytes, result.content_hash) == ("/bolag/läsmig.txt", 3, None)
