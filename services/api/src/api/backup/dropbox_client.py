"""Writing an archive into the Dropbox app folder (port of src/extensions/general/cloud-backup/lib/dropbox-client.ts).

A file that fits one chunk goes in one files/upload call, a larger one through an upload session, 8 MB at a time as it is
read, so memory holds a chunk or two and never the file. Both overwrite: Dropbox makes missing folders and keeps its own
version history. Every upload is checked against the content_hash Dropbox reports: a backup corrupted in silence is worse
than a failed one."""

import hashlib
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

import httpx

from api.backup.cloud_provider import FileBytes
from api.backup.provider_answer import read_json, read_text
from api.backup.upload_chunks import upload_chunks
from api.common import fetch as fetch_module
from api.common.js_error import js_slice
from api.common.js_json import js_stringify
from api.common.zod import js_trim

CONTENT_API = "https://content.dropboxapi.com/2"
# Well inside Dropbox's 150 MB per request.
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
_CHUNK_MAX_ATTEMPTS = 3
# Dropbox's content_hash is defined over 4 MB blocks: not our chunk size.
_CONTENT_HASH_BLOCK_BYTES = 4 * 1024 * 1024
_ILLEGAL_IN_NAME = '/:?*"<>|\\'


@dataclass(frozen=True, slots=True)
class DropboxUploadResult:
  path: str
  """In the app folder; the file's handle in the sync state."""
  name: str
  size_bytes: int
  content_hash: str | None


class DropboxContentHasher:
  """Dropbox's content hash, the only checksum it reports, over bytes that arrive in parts of any size: the SHA-256 of the
  joined SHA-256 digests of each 4 MB block."""

  def __init__(self) -> None:
    self._digests = b""
    self._block = hashlib.sha256()
    self._in_block = 0

  def update(self, data: bytes) -> None:
    view = memoryview(data)
    at = 0
    while at < len(view):
      take = min(_CONTENT_HASH_BLOCK_BYTES - self._in_block, len(view) - at)
      self._block.update(view[at : at + take])
      self._in_block += take
      at += take
      if self._in_block == _CONTENT_HASH_BLOCK_BYTES:
        self._digests += self._block.digest()
        self._block = hashlib.sha256()
        self._in_block = 0

  def hexdigest(self) -> str:
    return hashlib.sha256(self._digests + (self._block.digest() if self._in_block else b"")).hexdigest()


def dropbox_content_hash(data: bytes) -> str:
  hasher = DropboxContentHasher()
  hasher.update(data)
  return hasher.hexdigest()


def ascii_json(value: Any) -> str:
  """asciiJson: a call's arguments travel in the Dropbox-API-Arg header, which must be ASCII, so every other UTF-16 unit of a
  Swedish name is written as a \\uXXXX escape, which Dropbox reads back."""
  out: list[str] = []
  for char in js_stringify(value):
    if ord(char) < 128:
      out.append(char)
      continue
    units = char.encode("utf-16-be")
    out.extend(f"\\u{units[i : i + 2].hex()}" for i in range(0, len(units), 2))
  return "".join(out)


def sanitize_dropbox_name(name: str) -> str:
  """sanitizeDropboxName: a company or file name as one path component. Dropbox refuses some characters, and a name with a
  slash must not reach into another folder."""
  kept = "".join("-" if char in _ILLEGAL_IN_NAME else char for char in name if ord(char) >= 0x20 and ord(char) != 0x7F)
  return js_slice(js_trim(kept).rstrip(". "), 180) or "foretag"


class _DropboxRefusal(Exception):
  """An answer Dropbox gives however often it is asked (a bad path, a missing scope, a dead token)."""


async def upload_dropbox_file(access_token: str, path: str, data: FileBytes) -> DropboxUploadResult:
  """uploadDropboxFile: write the file to `path` ("/Testbolag AB (556000-0000)/Arkiv 2024.zip", in the app folder) over what is
  there. Once more, from the file's first byte, when the stored hash is not that of what was sent."""
  result, expected = await _stream_upload(access_token, path, data)
  if result.content_hash and result.content_hash != expected:
    result, expected = await _stream_upload(access_token, path, data)
  if result.content_hash and result.content_hash != expected:
    raise RuntimeError(f"Dropbox upload checksum mismatch: expected {expected}, got {result.content_hash}")
  return result


def _commit_arg(path: str) -> dict[str, Any]:
  # No desktop notification for a nightly backup, and never "Arkiv 2024 (1).zip": the fingerprints rely on the overwrite.
  return {"path": path, "mode": "overwrite", "mute": True, "autorename": False}


async def _stream_upload(access_token: str, path: str, data: FileBytes) -> tuple[DropboxUploadResult, str]:
  """The stored file, and the content hash of the bytes sent. A session is not taken up again by a later run: the sync keeps
  its progress per file and sends this one over."""
  hasher = DropboxContentHasher()
  session_id: str | None = None
  offset = 0

  async def stored(response: httpx.Response, size: int) -> tuple[DropboxUploadResult, str]:
    meta = await read_json(response)
    reported = meta.get("size")
    result = DropboxUploadResult(
      path=meta.get("path_display") or meta.get("path_lower") or path,
      name=meta["name"],
      size_bytes=int(reported) if isinstance(reported, int | float) else size,
      content_hash=meta.get("content_hash"),
    )
    return result, hasher.hexdigest()

  async with aclosing(upload_chunks(data(), UPLOAD_CHUNK_BYTES)) as chunks:
    async for chunk in chunks:
      hasher.update(chunk.data)
      size = offset + len(chunk.data)
      cursor = {"session_id": session_id, "offset": offset}
      if session_id is None and chunk.last:
        return await stored(await _content_fetch(access_token, "/files/upload", _commit_arg(path), chunk.data), size)
      if session_id is None:
        started = await _content_fetch(access_token, "/files/upload_session/start", {"close": False}, chunk.data)
        session_id = (await read_json(started))["session_id"]
      elif chunk.last:
        finish = {"cursor": cursor, "commit": _commit_arg(path)}
        return await stored(await _content_fetch(access_token, "/files/upload_session/finish", finish, chunk.data), size)
      else:
        appended = await _content_fetch(access_token, "/files/upload_session/append_v2", {"cursor": cursor, "close": False}, chunk.data)
        await appended.aclose()
      offset = size
  # upload_chunks always ends on a last chunk, which returns above.
  raise RuntimeError("Dropbox upload ended without its last chunk")


async def _refusal_text(response: httpx.Response) -> str:
  try:
    body = await read_text(response)
  except Exception:
    body = ""
  return f"{response.status_code} {body[:200]}"


async def _content_fetch(access_token: str, endpoint: str, arg: Any, body: bytes) -> httpx.Response:
  """One request, retried on a network error, a 429 or a 5xx."""
  headers = {"Authorization": f"Bearer {access_token}", "Dropbox-API-Arg": ascii_json(arg), "Content-Type": "application/octet-stream"}
  last_error: Exception | None = None
  for _ in range(_CHUNK_MAX_ATTEMPTS):
    try:
      response = await fetch_module.fetch(f"{CONTENT_API}{endpoint}", {"method": "POST", "headers": headers, "body": body})
    except Exception as error:
      last_error = error
      continue
    if response.is_success:
      return response
    detail = f"Dropbox {endpoint} failed: {await _refusal_text(response)}"
    if response.status_code != 429 and response.status_code < 500:
      raise _DropboxRefusal(detail)
    last_error = RuntimeError(detail)
  raise last_error or RuntimeError(f"Dropbox {endpoint} failed after retries")
