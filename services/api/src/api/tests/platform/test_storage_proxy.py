"""Port of src/app/api/storage/__tests__/route.test.ts: the same-origin storage proxy.

Storage is faked with an httpx.MockTransport (Accounted stubbed fetch). The document rows are real
document_attachments rows. The path resolution helpers belong to bookkeeping (lib/core/documents/storage-proxy.ts,
still PortStubs), so they are replaced by doubles that resolve onto a fake storage host the way the TS resolved onto
Supabase: signed documents-bucket paths only, token required.
"""

import json
import re
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import unquote, urlencode
from uuid import uuid4

import httpx
import pytest
from api.bookkeeping.service import StorageProxyResolution
from api.storage import endpoints
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

STORAGE = "https://storage.test"
OPAQUE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:"
ALLOWED = re.compile(r"^(sign|upload/sign)/documents/[^/]+")
INLINE_SAFE = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif"}


def resolve(object_path: str, query: list[tuple[str, str]]) -> StorageProxyResolution:
  if not ALLOWED.match(object_path):
    return StorageProxyResolution(ok=False, reason="unsupported_path")
  if not dict(query).get("token"):
    return StorageProxyResolution(ok=False, reason="missing_token")
  return StorageProxyResolution(ok=True, url=f"{STORAGE}/storage/v1/object/{object_path}?{urlencode(query)}")


def inline_safe(mime_type: str | None) -> str | None:
  essence = (mime_type or "").split(";")[0].strip().lower()
  return essence if essence in INLINE_SAFE else None


def document_key(object_path: str) -> str | None:
  prefix = "sign/documents/"
  return unquote(object_path[len(prefix) :]) if object_path.startswith(prefix) else None


async def read_with_cap(chunks: AsyncIterator[bytes], max_bytes: int) -> bytes | None:
  total = bytearray()
  async for chunk in chunks:
    total += chunk
    if len(total) > max_bytes:
      return None
  return bytes(total)


class Storage:
  def __init__(self) -> None:
    self.requests: list[httpx.Request] = []
    self.response: httpx.Response | Exception = httpx.Response(200)

  def handler(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    if isinstance(self.response, Exception):
      raise self.response
    return self.response


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> Storage:
  fake = Storage()
  monkeypatch.setattr(endpoints, "resolve_upstream_storage_url", resolve)
  monkeypatch.setattr(endpoints, "inline_safe_mime_type", inline_safe)
  monkeypatch.setattr(endpoints, "opaque_document_csp", lambda: OPAQUE_CSP)
  monkeypatch.setattr(endpoints, "document_key_from_proxy_path", document_key)
  monkeypatch.setattr(endpoints, "read_body_with_cap", read_with_cap)
  monkeypatch.setattr(endpoints, "upstream_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
  return fake


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  seen: list[str] = []
  original = endpoints.find_document_by_storage_path

  async def spy(session: AsyncSession, key: str) -> Any:
    seen.append(key)
    return await original(session, key)

  monkeypatch.setattr(endpoints, "find_document_by_storage_path", spy)
  return seen


def upstream(body: bytes | None, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
  return httpx.Response(status, content=body or b"", headers={"content-type": "application/pdf", "content-length": str(len(body or b"")), **(headers or {})})


async def document(session: AsyncSession, seeded: Seeded, storage_path: str, file_name: str = "kvitto.pdf", mime_type: str = "application/pdf") -> None:
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
      VALUES (:id, :u, :c, :path, :name, 1024, :mime, :sha)
    """),
    {"id": uuid4(), "u": seeded.user_id, "c": seeded.company_id, "path": storage_path, "name": file_name, "mime": mime_type, "sha": uuid4().hex.ljust(64, "0")},
  )


class TestStorageProxy:
  @pytest.mark.asyncio
  async def test_forwards_a_signed_upload_put_to_our_storage_host(self, client: httpx.AsyncClient, storage: Storage, lookups: list[str]) -> None:
    storage.response = httpx.Response(200, json={"Key": "documents/x"})
    response = await client.put(
      "/storage/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf?token=eyJ.sig",
      content=b"%PDF-1.4 hello",
      headers={"content-type": "application/pdf", "x-upsert": "false"},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
    # Storage's own JSON envelope, not object bytes: relayed as is.
    assert response.headers["content-type"] == "application/json"
    assert "content-security-policy" not in response.headers
    assert lookups == []
    assert len(storage.requests) == 1
    sent = storage.requests[0]
    assert str(sent.url) == f"{STORAGE}/storage/v1/object/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf?token=eyJ.sig"
    assert sent.method == "PUT"
    assert sent.headers["content-type"] == "application/pdf"
    assert sent.headers["x-upsert"] == "false"
    assert sent.content == b"%PDF-1.4 hello"

  @pytest.mark.asyncio
  async def test_streams_a_signed_download_and_serves_the_db_validated_type_when_inline_safe(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage, lookups: list[str]
  ) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/kvitto.pdf")
    storage.response = upstream(
      b"%PDF-1.4 bytes", headers={"content-type": "text/html", "content-disposition": 'inline; filename="evil.html"', "set-cookie": "leak=1", "etag": '"abc"'}
    )
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?token=eyJ.sig")
    assert response.status_code == 200
    assert response.content == b"%PDF-1.4 bytes"
    # The upstream (uploader-declared) type and disposition are ignored; the document row decides.
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == "inline; filename=\"kvitto.pdf\"; filename*=UTF-8''kvitto.pdf"
    assert "content-security-policy" not in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["etag"] == '"abc"'
    assert "set-cookie" not in response.headers
    assert lookups == ["co-1/user-1/kvitto.pdf"]
    assert str(storage.requests[0].url) == f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token=eyJ.sig"
    assert storage.requests[0].method == "GET"

  @pytest.mark.asyncio
  async def test_looks_the_document_up_by_its_percent_decoded_key_and_tolerates_legacy_type_spelling(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage, lookups: list[str]
  ) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/kvitto maj.pdf", "kvitto maj.pdf", "Application/PDF; charset=binary")
    storage.response = upstream(b"%PDF-1.4 bytes")
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto%20maj.pdf?token=t")
    assert response.headers["content-type"] == "application/pdf"
    assert lookups == ["co-1/user-1/kvitto maj.pdf"]

  @pytest.mark.asyncio
  async def test_honours_storages_download_convention_for_an_inline_safe_type(self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/kvitto.pdf")
    storage.response = upstream(b"%PDF-1.4 bytes")
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?token=t&download=")
    assert response.headers["content-type"] == "application/pdf"
    assert 'attachment; filename="kvitto.pdf"' in response.headers["content-disposition"]

    named = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?token=t&download=mars.pdf")
    assert 'attachment; filename="mars.pdf"' in named.headers["content-disposition"]

  @pytest.mark.asyncio
  async def test_serves_a_document_whose_stored_type_is_active_content_as_an_opaque_attachment(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage
  ) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/mail.html", "mail.html", "text/html")
    storage.response = upstream(
      b"<script>alert(document.cookie)</script>", headers={"content-type": "text/html", "content-disposition": 'inline; filename="mail.html"'}
    )
    response = await client.get("/storage/sign/documents/co-1/user-1/mail.html?token=t")
    assert response.status_code == 200
    assert response.content == b"<script>alert(document.cookie)</script>"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == "attachment; filename=\"mail.html\"; filename*=UTF-8''mail.html"
    assert response.headers["content-security-policy"] == OPAQUE_CSP
    assert response.headers["x-content-type-options"] == "nosniff"

  @pytest.mark.asyncio
  @pytest.mark.parametrize("mime_type", ["image/svg+xml", "application/xml", "application/xhtml+xml", "application/json"])
  async def test_never_serves_active_types_from_the_proxy_with_their_own_type(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage, mime_type: str
  ) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/underlag", "underlag", mime_type)
    storage.response = upstream(b"<x/>", headers={"content-type": mime_type})
    response = await client.get("/storage/sign/documents/co-1/user-1/underlag?token=t")
    assert response.headers["content-type"] == "application/octet-stream"
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["content-security-policy"] == OPAQUE_CSP

  @pytest.mark.asyncio
  async def test_serves_an_object_without_a_document_row_as_an_opaque_attachment_named_after_its_key(self, client: httpx.AsyncClient, storage: Storage) -> None:
    storage.response = upstream(b"PK...", headers={"content-type": "text/html", "content-disposition": 'inline; filename="x.html"'})
    response = await client.get("/storage/sign/documents/user-1/audit-packages/1700_audit%202026.zip?token=t")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == "attachment; filename=\"1700_audit 2026.zip\"; filename*=UTF-8''1700_audit%202026.zip"
    assert response.headers["content-security-policy"] == OPAQUE_CSP

  def test_falls_back_to_the_raw_key_segment_when_it_does_not_percent_decode(self) -> None:
    # decodeURIComponent throws on any malformed escape, so the TS keeps the whole segment undecoded.
    assert endpoints._file_name_from_object_path("x/a%zz%C3%A5.pdf") == "a%zz%C3%A5.pdf"
    assert endpoints._file_name_from_object_path("x/a%C3.pdf") == "a%C3.pdf"
    assert endpoints._file_name_from_object_path("x/a%C3%A5.pdf") == "aå.pdf"
    assert endpoints._file_name_from_object_path("x/") == "download"

  @pytest.mark.asyncio
  async def test_fails_closed_to_the_opaque_default_when_the_document_lookup_errors_or_throws(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    storage.response = upstream(b"%PDF-1.4 bytes")
    warned: list[str] = []
    monkeypatch.setattr(endpoints.log, "warn", lambda message, *args: warned.append(message))

    async def errored(session: AsyncSession, key: str) -> Any:
      await session.execute(text("SELECT * FROM no_such_table"))

    monkeypatch.setattr(endpoints, "find_document_by_storage_path", errored)
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?token=t")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-security-policy"] == OPAQUE_CSP
    assert warned == ["storage proxy document lookup failed"]

    async def thrown(session: AsyncSession, key: str) -> Any:
      raise ConnectionError("network")

    monkeypatch.setattr(endpoints, "find_document_by_storage_path", thrown)
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?token=t")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-security-policy"] == OPAQUE_CSP
    assert warned == ["storage proxy document lookup failed", "storage proxy document lookup threw"]

    # inlineSafeMimeType ran inside the TS try: a throw there also falls back to the opaque default.
    async def found(session: AsyncSession, key: str) -> Any:
      return endpoints.DocumentRow(mime_type="application/pdf", file_name="kvitto.pdf")

    def broken(mime_type: str | None) -> str | None:
      raise ValueError("bad mime")

    monkeypatch.setattr(endpoints, "find_document_by_storage_path", found)
    monkeypatch.setattr(endpoints, "inline_safe_mime_type", broken)
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?token=t")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-security-policy"] == OPAQUE_CSP
    assert warned[-1] == "storage proxy document lookup threw"

  @pytest.mark.asyncio
  async def test_does_not_consult_the_database_when_storage_rejects_the_token(self, client: httpx.AsyncClient, storage: Storage, lookups: list[str]) -> None:
    storage.response = httpx.Response(400, json={"statusCode": "400", "error": "InvalidJWT"})
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?token=bad")
    assert response.status_code == 400
    assert lookups == []
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-security-policy"] == OPAQUE_CSP

  @pytest.mark.asyncio
  async def test_answers_head_without_a_body_and_with_the_same_served_headers_as_get(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage
  ) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/kvitto.pdf")
    storage.response = httpx.Response(200, headers={"content-type": "text/html", "content-length": "14"})
    response = await client.head("/storage/sign/documents/co-1/user-1/kvitto.pdf?token=t")
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-length"] == "14"
    assert "content-security-policy" not in response.headers
    assert storage.requests[0].method == "HEAD"

  @pytest.mark.asyncio
  async def test_answers_head_without_a_body_and_relays_the_upstream_status(self, client: httpx.AsyncClient, storage: Storage, lookups: list[str]) -> None:
    storage.response = httpx.Response(404, headers={"content-type": "application/json"})
    response = await client.head("/storage/sign/documents/co-1/missing.pdf?token=t")
    assert response.status_code == 404
    assert response.content == b""
    assert lookups == []

  @pytest.mark.asyncio
  async def test_refuses_paths_outside_the_signed_documents_bucket_allowlist_without_touching_storage(
    self, client: httpx.AsyncClient, storage: Storage
  ) -> None:
    response = await client.get("/storage/public/documents/a.pdf?token=t")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "STORAGE_PROXY_UNSUPPORTED_PATH"
    assert response.json()["error"]["message"] == "Sökvägen stöds inte av lagringsproxyn."
    assert storage.requests == []

  @pytest.mark.asyncio
  async def test_refuses_a_link_without_its_signed_token(self, client: httpx.AsyncClient, storage: Storage) -> None:
    response = await client.get("/storage/sign/documents/co-1/a.pdf")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "STORAGE_PROXY_TOKEN_REQUIRED"
    assert storage.requests == []

  @pytest.mark.asyncio
  async def test_rejects_an_oversized_upload_before_forwarding_it(self, client: httpx.AsyncClient, storage: Storage) -> None:
    response = await client.put("/storage/upload/sign/documents/co-1/big.pdf?token=t", content=b"x", headers={"content-length": str(50 * 1024 * 1024 + 1)})
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "STORAGE_PROXY_BODY_TOO_LARGE"
    assert storage.requests == []

  @pytest.mark.asyncio
  async def test_rejects_an_oversized_upload_that_omits_its_content_length_without_buffering_it_all(self, client: httpx.AsyncClient, storage: Storage) -> None:
    pulled = 0

    async def endless() -> AsyncIterator[bytes]:
      nonlocal pulled
      while pulled < 200:
        pulled += 1
        yield b"\0" * (1024 * 1024)

    response = await client.put("/storage/upload/sign/documents/co-1/big.pdf?token=t", content=endless())
    assert response.status_code == 413
    assert storage.requests == []
    assert pulled < 60

  @pytest.mark.asyncio
  async def test_reports_storage_being_unreachable_as_502_instead_of_crashing(self, client: httpx.AsyncClient, storage: Storage) -> None:
    storage.response = httpx.ConnectError("ECONNRESET")
    response = await client.get("/storage/sign/documents/co-1/a.pdf?token=t")
    assert response.status_code == 502
    assert json.loads(response.content)["error"]["code"] == "STORAGE_PROXY_UPSTREAM_UNAVAILABLE"

  @pytest.mark.asyncio
  async def test_reports_any_upstream_send_failure_as_502_not_only_http_errors(self, client: httpx.AsyncClient, storage: Storage) -> None:
    storage.response = RuntimeError("fetch failed")
    response = await client.get("/storage/sign/documents/co-1/a.pdf?token=t")
    assert response.status_code == 502
    assert json.loads(response.content)["error"]["code"] == "STORAGE_PROXY_UPSTREAM_UNAVAILABLE"
    assert response.headers["access-control-allow-origin"]

  @pytest.mark.asyncio
  async def test_answers_cors_preflight(self, client: httpx.AsyncClient) -> None:
    response = await client.options("/storage/upload/sign/documents/co-1/a.pdf")
    assert response.status_code == 204
    assert "PUT" in response.headers["access-control-allow-methods"]
