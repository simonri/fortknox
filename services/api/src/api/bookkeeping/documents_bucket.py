"""Accounted's private `documents` storage bucket on Fortknox's file storage (the S3 form document-service.ts decides,
PLAN 4.6).

- An object of the bucket at path P is the file-storage key `documents/P` (tenancy's public_files convention for the
  `logos` and `invoice-fonts` buckets). Document paths themselves start with `documents/` (`documents/{company}/...`),
  as they did inside Supabase's bucket.
- The object's content type is kept with it (S3 ContentType; a JSON sidecar under `.meta/` on the local folder), and
  so is its creation time (S3 LastModified; the file's mtime), which the pending-upload cleanup reads. A folder is
  listed in name order, optionally only the names starting with `search` (Supabase's list options).
- An upload never overwrites unless asked (Supabase's upsert: false): the second writer gets Supabase's
  "The resource already exists".
- Signed URLs keep Supabase's shape on the API origin (RULINGS 7):
  `{API_BASE_URL}/storage/v1/object/sign/documents/<key>?token=...` for a download and
  `.../object/upload/sign/documents/<key>?token=...` for an upload. The token is an HMAC (FORTKNOX_STORAGE_SIGNING_SECRET)
  over the operation, the bucket key and the expiry; storage_object_endpoints.py serves both, and the /storage proxy
  (storage_proxy.py) forwards to them. Supabase's own token was a JWT over the same three facts.

Accounted ran document storage calls on two clients (the caller's, under storage RLS, and the service role for the
WORM bucket's removals); Fortknox has one, the API's own credentials, and authorization is the callers' row checks.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import anyio
import structlog
from botocore.exceptions import ClientError

from api.common.file_storage import LocalFileStorage, S3FileStorage, UnconfiguredFileStorage, file_storage
from api.settings import Environment, settings

log = structlog.get_logger("documents-bucket")

DOCUMENTS_BUCKET = "documents"

# Supabase Storage's messages, which the callers' error paths saw.
DUPLICATE_MESSAGE = "The resource already exists"
NOT_FOUND_MESSAGE = "Object not found"
SIGNING_UNCONFIGURED_MESSAGE = "Storage signing is not configured"


@dataclass(frozen=True, slots=True)
class StoredBlob:
  """A downloaded object: its bytes and the content type it was stored with ('' when unknown, as Blob#type)."""

  data: bytes
  type: str = ""


@dataclass(frozen=True, slots=True)
class ListedObject:
  """One entry of a folder listing (storage.list): its name in the folder, an id (None for a sub-folder, as
  Supabase listed folders) and its creation time as an ISO string."""

  name: str
  id: str | None
  created_at: str | None


class DocumentsBucket(Protocol):
  async def download(self, path: str) -> tuple[StoredBlob | None, str | None]: ...

  async def upload(self, path: str, data: bytes, content_type: str, *, upsert: bool = False) -> str | None: ...

  async def remove(self, paths: Sequence[str]) -> str | None: ...

  async def list(self, folder: str, *, limit: int, offset: int = 0, search: str | None = None) -> tuple[list[ListedObject] | None, str | None]: ...

  async def exists(self, path: str) -> bool: ...

  async def ensure(self) -> None: ...


def _key(path: str) -> str:
  return f"{DOCUMENTS_BUCKET}/{path}"


def _iso(ts: float) -> str:
  return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")


class LocalDocumentsBucket:
  """The bucket on the local file folder (development and tests without MinIO)."""

  def __init__(self, storage: LocalFileStorage) -> None:
    self.storage = storage

  def _file(self, path: str) -> Path:
    return self.storage._path(_key(path))

  def _meta(self, path: str) -> Path:
    return self.storage._path(f".meta/{_key(path)}.json")

  async def download(self, path: str) -> tuple[StoredBlob | None, str | None]:
    file, meta = self._file(path), self._meta(path)

    def read() -> tuple[StoredBlob | None, str | None]:
      if not file.is_file():
        return None, NOT_FOUND_MESSAGE
      content_type = json.loads(meta.read_text())["content_type"] if meta.is_file() else ""
      return StoredBlob(file.read_bytes(), content_type), None

    return await anyio.to_thread.run_sync(read)

  async def upload(self, path: str, data: bytes, content_type: str, *, upsert: bool = False) -> str | None:
    file, meta = self._file(path), self._meta(path)

    def write() -> str | None:
      file.parent.mkdir(parents=True, exist_ok=True)
      meta.parent.mkdir(parents=True, exist_ok=True)
      try:
        with file.open("wb" if upsert else "xb") as fh:
          fh.write(data)
      except FileExistsError:
        return DUPLICATE_MESSAGE
      meta.write_text(json.dumps({"content_type": content_type}))
      return None

    return await anyio.to_thread.run_sync(write)

  async def remove(self, paths: Sequence[str]) -> str | None:
    def delete() -> None:
      for path in paths:
        self._file(path).unlink(missing_ok=True)
        self._meta(path).unlink(missing_ok=True)

    await anyio.to_thread.run_sync(delete)
    return None

  async def list(self, folder: str, *, limit: int, offset: int = 0, search: str | None = None) -> tuple[list[ListedObject] | None, str | None]:
    directory = self._file(folder.rstrip("/"))

    def entries() -> list[ListedObject]:
      if not directory.is_dir():
        return []
      found = [
        ListedObject(p.name, p.name if p.is_file() else None, _iso(p.stat().st_mtime) if p.is_file() else None)
        for p in directory.iterdir()
        if p.name.startswith(search or "")
      ]
      found.sort(key=lambda o: o.name)
      return found[offset : offset + limit]

    return await anyio.to_thread.run_sync(entries), None

  async def exists(self, path: str) -> bool:
    return await anyio.to_thread.run_sync(self._file(path).is_file)

  async def ensure(self) -> None:
    return None


def _client_error_code(error: ClientError) -> str:
  return str(error.response.get("Error", {}).get("Code", ""))


class S3DocumentsBucket:
  """The bucket on the S3-compatible store (MinIO in the local stack, R2 in production)."""

  def __init__(self, storage: S3FileStorage) -> None:
    self.storage = storage

  async def download(self, path: str) -> tuple[StoredBlob | None, str | None]:
    def read() -> tuple[StoredBlob | None, str | None]:
      try:
        obj = self.storage.client.get_object(Bucket=self.storage.bucket, Key=_key(path))
      except ClientError as e:
        if _client_error_code(e) in ("NoSuchKey", "404"):
          return None, NOT_FOUND_MESSAGE
        return None, str(e)
      return StoredBlob(obj["Body"].read(), obj.get("ContentType") or ""), None

    return await anyio.to_thread.run_sync(read)

  def _head(self, path: str) -> bool:
    try:
      self.storage.client.head_object(Bucket=self.storage.bucket, Key=_key(path))
    except ClientError as e:
      if _client_error_code(e) in ("NoSuchKey", "404", "NotFound"):
        return False
      raise
    return True

  async def upload(self, path: str, data: bytes, content_type: str, *, upsert: bool = False) -> str | None:
    def write() -> str | None:
      try:
        if upsert:
          self.storage.client.put_object(Bucket=self.storage.bucket, Key=_key(path), Body=data, ContentType=content_type)
          return None
        if self._head(path):
          return DUPLICATE_MESSAGE
        # The conditional write closes the head/put race where the store supports it (R2, MinIO since 2024-08).
        self.storage.client.put_object(Bucket=self.storage.bucket, Key=_key(path), Body=data, ContentType=content_type, IfNoneMatch="*")
      except ClientError as e:
        if _client_error_code(e) in ("PreconditionFailed", "412", "ConditionalRequestConflict"):
          return DUPLICATE_MESSAGE
        return str(e)
      return None

    return await anyio.to_thread.run_sync(write)

  async def remove(self, paths: Sequence[str]) -> str | None:
    def delete() -> str | None:
      try:
        for path in paths:
          self.storage.client.delete_object(Bucket=self.storage.bucket, Key=_key(path))
      except ClientError as e:
        return str(e)
      return None

    return await anyio.to_thread.run_sync(delete)

  async def list(self, folder: str, *, limit: int, offset: int = 0, search: str | None = None) -> tuple[list[ListedObject] | None, str | None]:
    prefix = _key(folder).rstrip("/") + "/"

    def entries() -> tuple[list[ListedObject] | None, str | None]:
      found: list[ListedObject] = []
      try:
        for page in self.storage.client.get_paginator("list_objects_v2").paginate(Bucket=self.storage.bucket, Prefix=prefix + (search or ""), Delimiter="/"):
          for item in page.get("Contents", []):
            modified = item.get("LastModified")
            found.append(ListedObject(item["Key"][len(prefix) :], item.get("ETag") or item["Key"], _iso(modified.timestamp()) if modified else None))
          for sub in page.get("CommonPrefixes", []):
            found.append(ListedObject(sub["Prefix"][len(prefix) :].rstrip("/"), None, None))
          # Pages come in key order, so the first `offset + limit` entries by name are all read once there are that many.
          if len(found) >= offset + limit:
            break
      except ClientError as e:
        return None, str(e)
      found.sort(key=lambda o: o.name)
      return found[offset : offset + limit], None

    return await anyio.to_thread.run_sync(entries)

  async def exists(self, path: str) -> bool:
    return await anyio.to_thread.run_sync(lambda: self._head(path))

  async def ensure(self) -> None:
    """Create the bucket when it is missing (Accounted's ensureDocumentsBucket created the private `documents`
    bucket; here the one Fortknox bucket holds every Accounted bucket under its own prefix)."""

    def check() -> None:
      try:
        self.storage.client.head_bucket(Bucket=self.storage.bucket)
      except ClientError as e:
        if _client_error_code(e) not in ("404", "NoSuchBucket", "NotFound"):
          raise
        self.storage.client.create_bucket(Bucket=self.storage.bucket)

    # Accounted ignored both the getBucket and the createBucket error (the upload then reports the real problem): a
    # credential without bucket-level rights (HeadBucket) must not fail every upload.
    try:
      await anyio.to_thread.run_sync(check)
    except Exception as e:
      log.warning("documents bucket check failed", reason=str(e))


class UnconfiguredDocumentsBucket:
  """Production without a bucket: nothing can be stored, nothing is there to read."""

  async def download(self, path: str) -> tuple[StoredBlob | None, str | None]:
    return None, NOT_FOUND_MESSAGE

  async def upload(self, path: str, data: bytes, content_type: str, *, upsert: bool = False) -> str | None:
    return "File storage isn't set up yet, so files can't be saved."

  async def remove(self, paths: Sequence[str]) -> str | None:
    return None

  async def list(self, folder: str, *, limit: int, offset: int = 0, search: str | None = None) -> tuple[list[ListedObject] | None, str | None]:
    return [], None

  async def exists(self, path: str) -> bool:
    return False

  async def ensure(self) -> None:
    return None


def documents_bucket() -> DocumentsBucket:
  """The documents bucket on the configured file storage (tests replace this function with a fake bucket)."""
  storage = file_storage()
  if isinstance(storage, S3FileStorage):
    return S3DocumentsBucket(storage)
  if isinstance(storage, LocalFileStorage):
    return LocalDocumentsBucket(storage)
  assert isinstance(storage, UnconfiguredFileStorage)
  return UnconfiguredDocumentsBucket()


# ── Signed URLs ─────────────────────────────────────────────────────────────────────────────────────────────────────

type SignedOp = str  # "download" | "upload"

SIGNED_DOWNLOAD_PREFIX = "/storage/v1/object/sign/"
SIGNED_UPLOAD_PREFIX = "/storage/v1/object/upload/sign/"
SIGNED_UPLOAD_TTL_SECONDS = 2 * 60 * 60  # Supabase's createSignedUploadUrl: two hours


@cache
def _process_secret() -> bytes:
  return secrets.token_bytes(32)


def _signing_key() -> bytes | None:
  """FORTKNOX_STORAGE_SIGNING_SECRET; outside production an unset secret is a per-process random one (a signed URL
  then dies with the process, well inside its two hours in development), in production it is no signing at all."""
  if settings.STORAGE_SIGNING_SECRET:
    return hashlib.sha256(b"fortknox-storage-signing\x00" + settings.STORAGE_SIGNING_SECRET.encode()).digest()
  if settings.ENV == Environment.production:
    return None
  return _process_secret()


def _b64(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(value: str) -> bytes:
  return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def sign_object_token(op: SignedOp, path: str, expires_at: int) -> str | None:
  """A token for one operation on one documents-bucket object until `expires_at` (unix seconds); None without a
  signing key."""
  key = _signing_key()
  if key is None:
    return None
  payload = _b64(json.dumps({"op": op, "url": _key(path), "exp": expires_at}, separators=(",", ":"), ensure_ascii=False).encode())
  signature = _b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())
  return f"{payload}.{signature}"


def verify_object_token(token: str, op: SignedOp, path: str, now: float | None = None) -> bool:
  """True when `token` grants `op` on exactly this object and has not expired."""
  key = _signing_key()
  if key is None or token.count(".") != 1:
    return False
  payload, signature = token.split(".")
  expected = _b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())
  if not hmac.compare_digest(expected, signature):
    return False
  try:
    claims = json.loads(_unb64(payload))
  except (ValueError, UnicodeDecodeError):
    return False
  current = time.time() if now is None else now
  return claims.get("op") == op and claims.get("url") == _key(path) and isinstance(claims.get("exp"), int) and claims["exp"] > current


def _encode_object_path(path: str) -> str:
  """The key as storage-js's encodeURI left it in a signed URL."""
  return quote(path, safe="/;,:@&=+$!*'()~#?")


def signed_object_url(op: SignedOp, path: str, token: str) -> str:
  prefix = SIGNED_DOWNLOAD_PREFIX if op == "download" else SIGNED_UPLOAD_PREFIX
  return f"{settings.API_BASE_URL.rstrip('/')}{prefix}{DOCUMENTS_BUCKET}/{_encode_object_path(path)}?token={token}"


async def create_signed_url(bucket: DocumentsBucket, path: str, expires_in_seconds: int) -> tuple[str | None, str | None]:
  """storage.createSignedUrl(path, ttl): (url, None), or (None, the error) when the object does not exist (Supabase
  refused to sign a missing object, which the dual-layout fallback relies on) or signing is not configured."""
  if not await bucket.exists(path):
    return None, NOT_FOUND_MESSAGE
  token = sign_object_token("download", path, int(time.time()) + int(expires_in_seconds))
  if token is None:
    return None, SIGNING_UNCONFIGURED_MESSAGE
  return signed_object_url("download", path, token), None


async def create_signed_upload_url(path: str) -> tuple[str | None, str | None]:
  """storage.createSignedUploadUrl(path, { upsert: false }): a URL accepting one PUT of the bytes for two hours."""
  token = sign_object_token("upload", path, int(time.time()) + SIGNED_UPLOAD_TTL_SECONDS)
  if token is None:
    return None, SIGNING_UNCONFIGURED_MESSAGE
  return signed_object_url("upload", path, token), None
