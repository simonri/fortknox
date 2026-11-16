"""Accounted's public storage buckets (`logos`, `invoice-fonts`) on Fortknox's file storage (api.common.file_storage).

An object of bucket B at path P is the storage key `B/P`. Its public URL keeps the shape of Supabase's getPublicUrl
on the API origin (RULINGS 7: the Supabase URL becomes FORTKNOX_API_BASE_URL):
`{API_BASE_URL}/storage/v1/object/public/B/P`. Listing a folder is the one operation the shared FileStorage protocol
lacks; it is answered here from the backend the storage is.
"""

from pathlib import Path

import anyio

from api.common.file_storage import FileStorage, LocalFileStorage, S3FileStorage, file_storage
from api.settings import settings


def _key(bucket: str, path: str) -> str:
  return f"{bucket}/{path}"


async def upload(bucket: str, path: str, content: bytes, content_type: str) -> None:
  await file_storage().put(_key(bucket, path), content, content_type)


async def remove(bucket: str, paths: list[str]) -> None:
  storage = file_storage()
  for path in paths:
    await storage.delete(_key(bucket, path))


async def list_names(bucket: str, folder: str) -> list[str]:
  """The object names directly in `folder` of the bucket (Supabase's storage.list(folder) names)."""
  storage: FileStorage = file_storage()
  prefix = _key(bucket, folder).rstrip("/") + "/"
  if isinstance(storage, LocalFileStorage):
    root = storage.root / prefix

    def names() -> list[str]:
      return sorted(p.name for p in Path(root).iterdir() if p.is_file()) if Path(root).is_dir() else []

    return await anyio.to_thread.run_sync(names)
  if isinstance(storage, S3FileStorage):

    def s3_names() -> list[str]:
      found: list[str] = []
      for page in storage.client.get_paginator("list_objects_v2").paginate(Bucket=storage.bucket, Prefix=prefix, Delimiter="/"):
        found.extend(item["Key"][len(prefix) :] for item in page.get("Contents", []))
      return found

    return await anyio.to_thread.run_sync(s3_names)
  return []


def public_url(bucket: str, path: str) -> str:
  return f"{settings.API_BASE_URL.rstrip('/')}/storage/v1/object/public/{bucket}/{path}"
