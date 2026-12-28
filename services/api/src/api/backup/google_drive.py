"""The Google Drive v3 client (port of src/extensions/general/cloud-backup/lib/google-drive.ts): find or make a folder,
check a stored id, and write a file, new or in place. The drive.file scope sees only what this app made.

Uploads are resumable and sent 8 MB at a time as the file is read, so memory holds a chunk or two and never the file. Each
chunk is retried on a passing failure, and the whole is checked against the md5 Drive reports: a backup corrupted in
silence is worse than a failed one."""

import contextlib
import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import quote

import httpx

from api.backup.cloud_provider import CloudScopeMissingError, FileBytes
from api.backup.provider_answer import read_json, read_text
from api.backup.upload_chunks import upload_chunks
from api.common import fetch as fetch_module
from api.common.fetch import FetchInit
from api.common.js_json import js_stringify

DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
# Resumable chunks must be multiples of 256 KiB.
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
_CHUNK_MAX_ATTEMPTS = 3
_RESULT_FIELDS = "id,name,size,webViewLink,md5Checksum"
_STORED_RANGE = re.compile(r"bytes=0-([0-9]+)")


class DriveFileGoneError(Exception):
  """The file to update is no longer there (404)."""

  def __init__(self, file_id: str) -> None:
    super().__init__(f"Drive file {file_id} no longer exists")


@dataclass(frozen=True, slots=True)
class DriveFile:
  id: str
  name: str


@dataclass(frozen=True, slots=True)
class FileMeta:
  id: str
  name: str
  trashed: bool
  """Also true inside a trashed parent."""


@dataclass(frozen=True, slots=True)
class UploadResult:
  id: str
  name: str
  size_bytes: int
  web_view_link: str
  md5_checksum: str | None


def _encode_uri_component(value: str) -> str:
  return quote(value, safe="-_.!~*'()")


def _bearer(access_token: str) -> dict[str, str]:
  return {"Authorization": f"Bearer {access_token}"}


def _is_insufficient_scope(response: httpx.Response, body: str) -> bool:
  """The access token lacks the Drive scope. A 403 about one file says none of this, and stays an ordinary failure."""
  if response.status_code != 403:
    return False
  return (
    "insufficient_scope" in response.headers.get("www-authenticate", "")
    or "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in body
    or "insufficient authentication scopes" in body
  )


async def _raise_drive_error(response: httpx.Response, prefix: str) -> NoReturn:
  body = await read_text(response)
  detail = f"{prefix} {response.status_code}: {body[:200]}"
  raise CloudScopeMissingError("Google Drive", detail) if _is_insufficient_scope(response, body) else RuntimeError(detail)


async def _drive_json(access_token: str, path: str, init: FetchInit | None = None) -> Any:
  init = init or {}
  headers = {**dict(init.get("headers") or {}), **_bearer(access_token)}
  response = await fetch_module.fetch(f"{DRIVE_API}{path}", {**init, "headers": headers})
  if not response.is_success:
    await _raise_drive_error(response, "Drive API")
  return await read_json(response)


def _escape_name(name: str) -> str:
  return name.replace("\\", "\\\\").replace("'", "\\'")


async def _find_folder_by_name(access_token: str, name: str, parent_id: str | None) -> DriveFile | None:
  q = " and ".join([f"mimeType = '{FOLDER_MIME}'", f"name = '{_escape_name(name)}'", f"'{parent_id or 'root'}' in parents", "trashed = false"])
  found = await _drive_json(access_token, f"/files?q={_encode_uri_component(q)}&fields=files(id,name)&pageSize=1")
  return DriveFile(found["files"][0]["id"], found["files"][0]["name"]) if found["files"] else None


async def ensure_folder(access_token: str, name: str, parent_id: str | None) -> DriveFile:
  """ensureFolder: the app's folder of that name under the parent (None: the Drive's root), made when there is none."""
  existing = await _find_folder_by_name(access_token, name, parent_id)
  if existing:
    return existing
  folder: dict[str, Any] = {"name": name, "mimeType": FOLDER_MIME}
  if parent_id:
    folder["parents"] = [parent_id]
  made = await _drive_json(
    access_token, "/files?fields=id,name", {"method": "POST", "headers": {"Content-Type": "application/json"}, "body": js_stringify(folder)}
  )
  return DriveFile(made["id"], made["name"])


async def get_file_meta(access_token: str, file_id: str) -> FileMeta | None:
  """getFileMeta: None when it is deleted or was never this app's. What is written into a trashed folder is purged with it,
  so a stored folder id is checked here before every upload."""
  response = await fetch_module.fetch(f"{DRIVE_API}/files/{_encode_uri_component(file_id)}?fields=id,name,trashed", {"headers": _bearer(access_token)})
  if response.status_code == 404:
    await response.aclose()
    return None
  if not response.is_success:
    await _raise_drive_error(response, "Drive API")
  meta = await read_json(response)
  return FileMeta(meta["id"], meta["name"], trashed=meta.get("trashed") is True)


@dataclass(frozen=True, slots=True)
class _UploadTarget:
  method: str
  url: str
  metadata: Mapping[str, Any] | None = None
  file_id: str | None = None


@dataclass(frozen=True, slots=True)
class _SentUpload:
  result: UploadResult
  md5: str
  """Of the bytes sent."""


async def upload_file(access_token: str, folder_id: str, file_name: str, data: FileBytes, content_type: str = "application/zip") -> UploadResult:
  """uploadFile: a new file in a folder."""
  target = _UploadTarget("POST", f"{DRIVE_UPLOAD_API}?uploadType=resumable&fields={_RESULT_FIELDS}", metadata={"name": file_name, "parents": [folder_id]})
  return await _verified_upload(lambda: _resumable_upload(access_token, data, content_type, target))


async def update_file(access_token: str, file_id: str, data: FileBytes, content_type: str = "application/zip") -> UploadResult:
  """updateFile: new content for an existing file. Drive keeps the earlier versions for about 30 days, which gives the backup
  a history without a file per day. Raises DriveFileGoneError."""
  url = f"{DRIVE_UPLOAD_API}/{_encode_uri_component(file_id)}?uploadType=resumable&fields={_RESULT_FIELDS}"
  target = _UploadTarget("PATCH", url, file_id=file_id)
  return await _verified_upload(lambda: _resumable_upload(access_token, data, content_type, target))


async def _verified_upload(run: Callable[[], Awaitable[_SentUpload]]) -> UploadResult:
  """Once more, from the file's first byte, when Drive's md5 is not that of what was sent."""
  sent = await run()
  if sent.result.md5_checksum and sent.result.md5_checksum != sent.md5:
    sent = await run()
  if sent.result.md5_checksum and sent.result.md5_checksum != sent.md5:
    raise RuntimeError(f"Drive upload checksum mismatch: expected {sent.md5}, got {sent.result.md5_checksum}")
  return sent.result


async def _start_session(access_token: str, content_type: str, target: _UploadTarget) -> str:
  """The upload session's URL. The length is left out: it is known once the file has been read."""
  response = await fetch_module.fetch(
    target.url,
    {
      "method": target.method,
      "headers": {**_bearer(access_token), "Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Type": content_type},
      "body": js_stringify(target.metadata) if target.metadata else None,
    },
  )
  if response.status_code == 404 and target.file_id:
    await response.aclose()
    raise DriveFileGoneError(target.file_id)
  if not response.is_success:
    await _raise_drive_error(response, "Drive upload init")
  await response.aclose()
  session_url = response.headers.get("location")
  if not session_url:
    raise RuntimeError("Drive upload init returned no session URL")
  return session_url


async def _resumable_upload(access_token: str, data: FileBytes, content_type: str, target: _UploadTarget) -> _SentUpload:
  """Only the request that ends the file names its length; those before it say `*`. 308: go on from where the session says it
  is. 200 or 201: done, with the file as the body."""
  session_url = await _start_session(access_token, content_type, target)
  md5 = hashlib.md5(usedforsecurity=False)
  # Drive holds every byte before it.
  offset = 0
  async with aclosing(upload_chunks(data(), UPLOAD_CHUNK_BYTES)) as chunks:
    async for chunk in chunks:
      md5.update(chunk.data)
      start = offset
      end = start + len(chunk.data)
      total = str(end) if chunk.last else "*"
      stalls = 0
      while True:
        rest = chunk.data[offset - start :]
        # An empty rest only ends a file: the empty file, or a last chunk the session holds but has not completed.
        response = await _send_chunk(session_url, rest, f"bytes {offset}-{end - 1}/{total}" if rest else f"bytes */{total}")

        if response.status_code == 308:
          await response.aclose()
          # Without a Range the whole request is taken as stored.
          stored = _STORED_RANGE.search(response.headers.get("range", ""))
          at = int(stored.group(1)) + 1 if stored else end
          if not start <= at <= end:
            # The bytes before this chunk are no longer held here to send again.
            raise RuntimeError(f"Drive upload session is at byte {at}, outside the chunk {start}-{end - 1}")
          stalls = 0 if at > offset else stalls + 1
          if stalls >= _CHUNK_MAX_ATTEMPTS:
            raise RuntimeError(f"Drive upload made no progress at byte {at}")
          offset = at
          if offset == end and not chunk.last:
            break
          continue
        if not response.is_success:
          raise RuntimeError(f"Drive upload failed: {response.status_code} {(await read_text(response))[:200]}")
        if not chunk.last:
          await response.aclose()
          raise RuntimeError(f"Drive upload completed at byte {end}, before the end of the file")
        stored_file = await read_json(response)
        return _SentUpload(
          UploadResult(
            id=stored_file["id"],
            name=stored_file["name"],
            size_bytes=int(stored_file["size"]) if stored_file.get("size") else end,
            web_view_link=stored_file.get("webViewLink") or f"https://drive.google.com/file/d/{stored_file['id']}/view",
            md5_checksum=stored_file.get("md5Checksum"),
          ),
          md5.hexdigest(),
        )
  # upload_chunks always ends on a last chunk, which returns or raises above.
  raise RuntimeError("Drive upload ended without its last chunk")


async def _send_chunk(session_url: str, body: bytes, content_range: str) -> httpx.Response:
  """One request to the upload session, retried on a network error or a 5xx."""
  last_error: Exception | None = None
  for _ in range(_CHUNK_MAX_ATTEMPTS):
    try:
      response = await fetch_module.fetch(
        session_url, {"method": "PUT", "headers": {"Content-Length": str(len(body)), "Content-Range": content_range}, "body": body}
      )
    except Exception as error:
      last_error = error
      continue
    if response.status_code < 500:
      return response
    last_error = RuntimeError(f"Drive chunk upload {response.status_code}")
    # An unread body keeps its connection busy, and repeated server errors would stall the requests after it.
    with contextlib.suppress(Exception):
      await response.aclose()
  raise last_error or RuntimeError("Drive chunk upload failed after retries")
