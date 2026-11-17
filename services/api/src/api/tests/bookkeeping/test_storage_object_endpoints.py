"""The documents bucket's signed object URLs (api.bookkeeping.documents_bucket mints them, storage_object_endpoints
serves them): Fortknox's stand-in for the Supabase Storage signed URLs Accounted handed out (DECISIONS
bookkeeping.api.12). No Accounted test exists for Supabase's server; these pin the contract the document service and
the /storage proxy rely on, on the local-folder bucket.
"""

import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from api.bookkeeping import documents_bucket as bucket_module
from api.bookkeeping.documents_bucket import LocalDocumentsBucket, StoredBlob
from api.bookkeeping.storage_proxy import OPAQUE_DOCUMENT_CSP
from api.common.file_storage import LocalFileStorage

pytestmark = pytest.mark.asyncio

KEY = "documents/co-1/user-1/1700000000000_kvitto.pdf"


@pytest.fixture
def local_bucket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LocalDocumentsBucket:
  bucket = LocalDocumentsBucket(LocalFileStorage(tmp_path))
  monkeypatch.setattr(bucket_module, "documents_bucket", lambda: bucket)
  return bucket


def path_and_query(url: str) -> str:
  parts = urlsplit(url)
  return f"{parts.path}?{parts.query}"


class TestSignedObjectUrls:
  async def test_a_signed_download_url_serves_the_bytes_inline_when_the_type_is_inline_safe(
    self, client: httpx.AsyncClient, local_bucket: LocalDocumentsBucket
  ) -> None:
    await local_bucket.upload(KEY, b"%PDF-1.4 x", "application/pdf")
    url, error = await bucket_module.create_signed_url(local_bucket, KEY, 60)
    assert error is None and url is not None
    assert f"/storage/v1/object/sign/documents/{KEY}?token=" in url
    res = await client.get(path_and_query(url))
    assert res.status_code == 200
    assert res.content == b"%PDF-1.4 x"
    assert res.headers["content-type"] == "application/pdf"
    assert res.headers["content-disposition"].startswith("inline")
    assert res.headers["x-content-type-options"] == "nosniff"

  async def test_active_content_is_served_as_an_opaque_attachment(self, client: httpx.AsyncClient, local_bucket: LocalDocumentsBucket) -> None:
    key = "documents/co-1/user-1/mail.html"
    await local_bucket.upload(key, b"<html><script>alert(1)</script></html>", "text/html")
    url, _ = await bucket_module.create_signed_url(local_bucket, key, 60)
    assert url is not None
    res = await client.get(path_and_query(url))
    assert res.headers["content-type"] == "application/octet-stream"
    assert res.headers["content-security-policy"] == OPAQUE_DOCUMENT_CSP
    assert res.headers["content-disposition"].startswith("attachment")

  async def test_refuses_to_sign_a_missing_object(self, local_bucket: LocalDocumentsBucket) -> None:
    assert await bucket_module.create_signed_url(local_bucket, KEY, 60) == (None, "Object not found")

  async def test_a_token_grants_one_operation_on_one_key_until_it_expires(self, client: httpx.AsyncClient, local_bucket: LocalDocumentsBucket) -> None:
    await local_bucket.upload(KEY, b"%PDF-1.4 x", "application/pdf")
    other = "documents/co-1/user-1/other.pdf"
    await local_bucket.upload(other, b"%PDF-1.4 y", "application/pdf")
    token = bucket_module.sign_object_token("download", KEY, int(time.time()) + 60)
    assert token is not None
    assert (await client.get(f"/storage/v1/object/sign/documents/{KEY}?token={token}")).status_code == 200
    # Another key, a tampered token, an upload token, an expired token, no token.
    assert (await client.get(f"/storage/v1/object/sign/documents/{other}?token={token}")).status_code == 400
    assert (await client.get(f"/storage/v1/object/sign/documents/{KEY}?token={token[:-2]}xx")).status_code == 400
    upload_token = bucket_module.sign_object_token("upload", KEY, int(time.time()) + 60)
    assert (await client.get(f"/storage/v1/object/sign/documents/{KEY}?token={upload_token}")).status_code == 400
    expired = bucket_module.sign_object_token("download", KEY, int(time.time()) - 1)
    assert (await client.get(f"/storage/v1/object/sign/documents/{KEY}?token={expired}")).status_code == 400
    assert (await client.get(f"/storage/v1/object/sign/documents/{KEY}")).status_code == 400

  async def test_a_signed_upload_url_stores_the_bytes_once_and_never_overwrites(self, client: httpx.AsyncClient, local_bucket: LocalDocumentsBucket) -> None:
    key = "documents/co-1/user-1/pending/up-1_faktura.pdf"
    url, error = await bucket_module.create_signed_upload_url(key)
    assert error is None and url is not None
    assert "/storage/v1/object/upload/sign/documents/" in url
    res = await client.put(path_and_query(url), content=b"%PDF-1.4 first", headers={"content-type": "application/pdf"})
    assert res.status_code == 200
    assert res.json() == {"Key": f"documents/{key}"}
    again = await client.put(path_and_query(url), content=b"%PDF-1.4 second", headers={"content-type": "application/pdf"})
    assert again.status_code == 409
    assert again.json()["message"] == "The resource already exists"
    assert await local_bucket.download(key) == (StoredBlob(b"%PDF-1.4 first", "application/pdf"), None)

  async def test_the_local_bucket_lists_a_folder_with_creation_times_and_removes_objects(self, local_bucket: LocalDocumentsBucket) -> None:
    await local_bucket.upload("documents/co/u/pending/a.pdf", b"a", "application/pdf")
    await local_bucket.upload("documents/co/u/pending/b.pdf", b"b", "application/pdf")
    items, error = await local_bucket.list("documents/co/u/pending", limit=100)
    assert error is None and items is not None
    assert sorted(i.name for i in items) == ["a.pdf", "b.pdf"]
    assert all(i.id and i.created_at for i in items)
    await local_bucket.remove(["documents/co/u/pending/a.pdf"])
    assert await local_bucket.exists("documents/co/u/pending/a.pdf") is False
    assert await local_bucket.exists("documents/co/u/pending/b.pdf") is True
