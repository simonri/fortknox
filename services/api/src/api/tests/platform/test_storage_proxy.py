"""Port of src/app/api/storage/__tests__/route.test.ts: the same-origin storage proxy.

Storage is faked with an httpx.MockTransport (Accounted stubbed fetch). The document rows are real
document_attachments rows, and the path helpers bookkeeping already ported (lib/core/documents/storage-proxy.ts at
b0b481b9d) are the real ones, resolving onto settings.API_BASE_URL.

The header token (storageTokenFromAuthorization and the three-argument resolveUpstreamStorageUrl of the f55bc8614
pin) is still a bookkeeping stub until bookkeeping.delta.28. Every case that goes through the route runs twice: the
`storage` fixture's "double" variant stands both in with the head contract, so the route is tested now; the "real"
variant runs the same case against bookkeeping's own functions and is behind_pin on storage-proxy.ts, so its executor
makes them pass.
"""

import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from api.bookkeeping.service import StorageProxyResolution
from api.common.observability.sink import ObservabilityContext, ObservabilityLevel, register_observability_sink, reset_observability_sink
from api.settings import settings
from api.storage import endpoints
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

STORAGE = "https://storage.test"
OPAQUE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:"
TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJ1cmwiOiJkb2N1bWVudHMveCJ9.c2ln"
ALLOWED = re.compile(r"^(sign|upload/sign)/documents/[^/]+")

REAL = pytest.param(
  "real",
  marks=behind_pin(
    "files", "src/lib/core/documents/storage-proxy.ts", "the header token (storageTokenFromAuthorization, resolveUpstreamStorageUrl(path, search, token))"
  ),
)


def token_from(header: str | None) -> str | None:
  """storageTokenFromAuthorization at the pin."""
  match = re.match(r"^Bearer +(\S+)$", (header or "").strip(), re.IGNORECASE)
  return match.group(1) if match else None


def resolve(object_path: str, query: list[tuple[str, str]], token: str | None) -> StorageProxyResolution:
  """resolveUpstreamStorageUrl at the pin, onto the fake storage host."""
  if not ALLOWED.match(object_path):
    return StorageProxyResolution(ok=False, reason="unsupported_path")
  if any(name == "token" for name, _ in query):
    return StorageProxyResolution(ok=False, reason="token_in_url")
  if not token:
    return StorageProxyResolution(ok=False, reason="missing_token")
  if token.startswith("gnubok_"):
    return StorageProxyResolution(ok=False, reason="api_key_as_token")
  return StorageProxyResolution(ok=True, url=f"{STORAGE}/storage/v1/object/{object_path}?{urlencode([('token', token), *query])}")


class Storage:
  def __init__(self) -> None:
    self.requests: list[httpx.Request] = []
    self.response: httpx.Response | Exception | Callable[[httpx.Request], Exception] = httpx.Response(200)

  def handler(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    if isinstance(self.response, Exception):
      raise self.response
    if callable(self.response):
      raise self.response(request)
    return self.response


@pytest.fixture(params=["double", REAL])
def storage(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Storage:
  fake = Storage()
  monkeypatch.setattr(settings, "API_BASE_URL", STORAGE)
  if request.param == "double":
    monkeypatch.setattr(endpoints, "storage_token_from_authorization", token_from)
    monkeypatch.setattr(endpoints, "resolve_upstream_storage_url_with_token", resolve)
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


class ReportingSink:
  name = "test"

  def __init__(self) -> None:
    self.reported: list[str] = []

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    self.reported.append(f"{error!r}\n{json.dumps(context, default=str)}")

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    self.reported.append(f"{message}\n{json.dumps(context, default=str)}")

  async def flush(self, timeout_ms: int | None = None) -> bool:
    return True


@pytest.fixture
def sink() -> Iterator[ReportingSink]:
  reporting = ReportingSink()
  register_observability_sink(reporting)
  yield reporting
  reset_observability_sink()


def bearer(token: str = TOKEN, **headers: str) -> dict[str, str]:
  """A request as the MCP tools tell a client to make it: no token in the URL, the token in the Authorization header."""
  return {"authorization": f"Bearer {token}", **headers}


def everything_sent_back(response: httpx.Response) -> str:
  """Every header and the body of a response: where a leaked token would show."""
  headers = "\n".join(f"{key}: {value}" for key, value in response.headers.items())
  return f"{headers}\n{response.text}"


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
  async def test_forwards_a_signed_upload_put_with_the_header_token_to_our_storage_host(
    self, client: httpx.AsyncClient, storage: Storage, lookups: list[str]
  ) -> None:
    storage.response = httpx.Response(200, json={"Key": "documents/x"})
    response = await client.put(
      "/storage/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf",
      content=b"%PDF-1.4 hello",
      headers=bearer(**{"content-type": "application/pdf", "x-upsert": "false"}),
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
    # Storage's own JSON envelope, not object bytes: relayed as is.
    assert response.headers["content-type"] == "application/json"
    assert "content-security-policy" not in response.headers
    assert lookups == []
    assert len(storage.requests) == 1
    sent = storage.requests[0]
    # Server to server, the token goes where storage reads it: its query.
    assert str(sent.url) == f"{STORAGE}/storage/v1/object/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf?token={TOKEN}"
    assert sent.method == "PUT"
    assert sent.headers["content-type"] == "application/pdf"
    assert sent.headers["x-upsert"] == "false"
    # The client's Authorization header is the proxy's credential, not storage's.
    assert "authorization" not in sent.headers
    assert TOKEN not in everything_sent_back(response)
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
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf", headers=bearer())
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
    assert str(storage.requests[0].url) == f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token={TOKEN}"
    assert storage.requests[0].method == "GET"
    assert "authorization" not in storage.requests[0].headers
    assert response.headers["referrer-policy"] == "no-referrer"
    assert TOKEN not in everything_sent_back(response)

  @pytest.mark.asyncio
  async def test_looks_the_document_up_by_its_percent_decoded_key_and_tolerates_legacy_type_spelling(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage, lookups: list[str]
  ) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/kvitto maj.pdf", "kvitto maj.pdf", "Application/PDF; charset=binary")
    storage.response = upstream(b"%PDF-1.4 bytes")
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto%20maj.pdf", headers=bearer())
    assert response.headers["content-type"] == "application/pdf"
    assert lookups == ["co-1/user-1/kvitto maj.pdf"]

  @pytest.mark.asyncio
  async def test_honours_storages_download_convention_for_an_inline_safe_type(self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/kvitto.pdf")
    storage.response = upstream(b"%PDF-1.4 bytes")
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?download=", headers=bearer())
    assert response.headers["content-type"] == "application/pdf"
    assert 'attachment; filename="kvitto.pdf"' in response.headers["content-disposition"]

    named = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf?download=mars.pdf", headers=bearer())
    assert 'attachment; filename="mars.pdf"' in named.headers["content-disposition"]
    # The parameter travels on to storage beside the header token.
    assert [str(r.url) for r in storage.requests] == [
      f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token={TOKEN}&download=",
      f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token={TOKEN}&download=mars.pdf",
    ]

  @pytest.mark.asyncio
  async def test_serves_a_document_whose_stored_type_is_active_content_as_an_opaque_attachment(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage
  ) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/mail.html", "mail.html", "text/html")
    storage.response = upstream(
      b"<script>alert(document.cookie)</script>", headers={"content-type": "text/html", "content-disposition": 'inline; filename="mail.html"'}
    )
    response = await client.get("/storage/sign/documents/co-1/user-1/mail.html", headers=bearer())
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
    response = await client.get("/storage/sign/documents/co-1/user-1/underlag", headers=bearer())
    assert response.headers["content-type"] == "application/octet-stream"
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["content-security-policy"] == OPAQUE_CSP

  @pytest.mark.asyncio
  async def test_serves_an_object_without_a_document_row_as_an_opaque_attachment_named_after_its_key(self, client: httpx.AsyncClient, storage: Storage) -> None:
    storage.response = upstream(b"PK...", headers={"content-type": "text/html", "content-disposition": 'inline; filename="x.html"'})
    response = await client.get("/storage/sign/documents/user-1/audit-packages/1700_audit%202026.zip", headers=bearer())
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
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf", headers=bearer())
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-security-policy"] == OPAQUE_CSP
    assert warned == ["storage proxy document lookup failed"]

    async def thrown(session: AsyncSession, key: str) -> Any:
      raise ConnectionError("network")

    monkeypatch.setattr(endpoints, "find_document_by_storage_path", thrown)
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf", headers=bearer())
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
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf", headers=bearer())
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-security-policy"] == OPAQUE_CSP
    assert warned[-1] == "storage proxy document lookup threw"

  @pytest.mark.asyncio
  async def test_does_not_consult_the_database_when_storage_rejects_the_token(self, client: httpx.AsyncClient, storage: Storage, lookups: list[str]) -> None:
    storage.response = httpx.Response(400, json={"statusCode": "400", "error": "InvalidJWT"})
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf", headers=bearer())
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
    response = await client.head("/storage/sign/documents/co-1/user-1/kvitto.pdf", headers=bearer())
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-length"] == "14"
    assert "content-security-policy" not in response.headers
    assert str(storage.requests[0].url) == f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token={TOKEN}"
    assert storage.requests[0].method == "HEAD"
    assert TOKEN not in everything_sent_back(response)

  @pytest.mark.asyncio
  async def test_answers_head_without_a_body_and_relays_the_upstream_status(self, client: httpx.AsyncClient, storage: Storage, lookups: list[str]) -> None:
    storage.response = httpx.Response(404, headers={"content-type": "application/json"})
    response = await client.head("/storage/sign/documents/co-1/missing.pdf", headers=bearer())
    assert response.status_code == 404
    assert response.content == b""
    assert lookups == []

  @pytest.mark.asyncio
  async def test_refuses_paths_outside_the_signed_documents_bucket_allowlist_without_touching_storage(
    self, client: httpx.AsyncClient, storage: Storage
  ) -> None:
    response = await client.get("/storage/public/documents/a.pdf", headers=bearer())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "STORAGE_PROXY_UNSUPPORTED_PATH"
    assert response.json()["error"]["message"] == "Sökvägen stöds inte av lagringsproxyn."
    assert storage.requests == []

  @pytest.mark.asyncio
  async def test_refuses_a_request_without_its_signed_token_on_every_method(self, client: httpx.AsyncClient, storage: Storage) -> None:
    path = "/storage/sign/documents/co-1/a.pdf"
    responses = [
      await client.get(path),
      await client.head(path),
      await client.put("/storage/upload/sign/documents/co-1/a.pdf", content=b"x"),
      # Not a Bearer credential: as good as none.
      await client.get(path, headers={"authorization": f"Basic {TOKEN}"}),
    ]
    for response in responses:
      assert response.status_code == 400
      assert response.headers["x-content-type-options"] == "nosniff"
      assert response.headers["referrer-policy"] == "no-referrer"
    for response in (r for r in responses if r.request.method != "HEAD"):
      error = response.json()["error"]
      assert error["code"] == "STORAGE_PROXY_TOKEN_REQUIRED"
      assert "Authorization: Bearer" in error["message_en"]
    assert storage.requests == []

  # CASA 2.1.1: no credential in a URL this application serves.
  @pytest.mark.asyncio
  async def test_refuses_a_token_in_the_query_string_on_every_method_with_or_without_the_header_and_forwards_nothing(
    self, client: httpx.AsyncClient, storage: Storage
  ) -> None:
    download = f"/storage/sign/documents/co-1/a.pdf?token={TOKEN}"
    upload = f"/storage/upload/sign/documents/co-1/a.pdf?token={TOKEN}"
    pulled = 0

    async def body() -> AsyncIterator[bytes]:
      nonlocal pulled
      pulled += 1
      yield b"x"

    responses = [
      await client.get(download),
      await client.head(download),
      await client.put(upload, content=body()),
      # The header does not excuse the URL.
      await client.get(download, headers=bearer()),
      await client.get(f"/storage/sign/documents/co-1/a.pdf?download=a.pdf&token={TOKEN}", headers=bearer()),
      await client.put(upload, content=b"x", headers=bearer()),
      # An empty value is still the parameter.
      await client.get("/storage/sign/documents/co-1/a.pdf?token=", headers=bearer()),
    ]
    for response in responses:
      assert response.status_code == 400
      assert TOKEN not in everything_sent_back(response)
    for response in (r for r in responses if r.request.method != "HEAD"):
      error = response.json()["error"]
      assert error["code"] == "STORAGE_PROXY_TOKEN_IN_URL"
      assert "Authorization: Bearer" in error["message_en"]
    assert storage.requests == []
    # Refused before the upload body is read.
    assert pulled == 0

  @pytest.mark.asyncio
  async def test_refuses_an_api_key_sent_as_the_token_instead_of_relaying_it_to_storage(self, client: httpx.AsyncClient, storage: Storage) -> None:
    api_key = "gnubok_sk_Zm9vYmFyYmF6cXV4"
    response = await client.get("/storage/sign/documents/co-1/a.pdf", headers=bearer(api_key))
    assert response.status_code == 400
    assert api_key not in everything_sent_back(response)
    assert response.json()["error"]["code"] == "STORAGE_PROXY_API_KEY_REFUSED"
    assert storage.requests == []

  @pytest.mark.asyncio
  async def test_never_hands_the_token_back_not_in_a_relayed_redirect_nor_in_any_header_or_error_body(
    self, client: httpx.AsyncClient, storage: Storage
  ) -> None:
    # Storage answering with a redirect to its own signed URL: not followed, and its Location is not relayed.
    storage.response = httpx.Response(
      302,
      headers={
        "location": f"{STORAGE}/storage/v1/object/sign/documents/co-1/a.pdf?token={TOKEN}",
        "content-location": f"/object/sign/documents/co-1/a.pdf?token={TOKEN}",
        "link": f'<{STORAGE}/x?token={TOKEN}>; rel="canonical"',
      },
    )
    redirected = await client.get("/storage/sign/documents/co-1/a.pdf", headers=bearer())
    assert redirected.status_code == 302
    assert "location" not in redirected.headers
    assert TOKEN not in everything_sent_back(redirected)
    assert len(storage.requests) == 1

    # Storage refusing the token in its own words.
    storage.response = httpx.Response(400, json={"statusCode": "400", "error": "InvalidJWT", "message": "jwt expired"})
    refused = await client.put("/storage/upload/sign/documents/co-1/a.pdf", content=b"x", headers=bearer())
    assert refused.status_code == 400
    assert TOKEN not in everything_sent_back(refused)

  @pytest.mark.asyncio
  async def test_logs_an_upstream_failure_without_the_token_even_when_the_error_quotes_the_url(
    self, client: httpx.AsyncClient, storage: Storage, sink: ReportingSink
  ) -> None:
    def failure(request: httpx.Request) -> Exception:
      error = TypeError(f"fetch failed for {request.url}")
      error.__cause__ = ConnectionError(f"connect to {request.url}")
      return error

    storage.response = failure
    response = await client.get("/storage/sign/documents/co-1/a.pdf", headers=bearer())
    assert response.status_code == 502
    assert TOKEN not in everything_sent_back(response)
    assert len(sink.reported) > 0
    assert TOKEN not in "\n".join(sink.reported)
    assert "[token]" in "\n".join(sink.reported)

  @pytest.mark.asyncio
  async def test_rejects_an_oversized_upload_before_forwarding_it(self, client: httpx.AsyncClient, storage: Storage) -> None:
    response = await client.put("/storage/upload/sign/documents/co-1/big.pdf", content=b"x", headers=bearer(**{"content-length": str(51 * 1024 * 1024)}))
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

    response = await client.put("/storage/upload/sign/documents/co-1/big.pdf", content=endless(), headers=bearer())
    assert response.status_code == 413
    assert storage.requests == []
    assert pulled < 60

  @pytest.mark.asyncio
  async def test_reports_storage_being_unreachable_as_502_instead_of_crashing(self, client: httpx.AsyncClient, storage: Storage) -> None:
    storage.response = httpx.ConnectError("ECONNRESET")
    response = await client.get("/storage/sign/documents/co-1/a.pdf", headers=bearer())
    assert response.status_code == 502
    assert json.loads(response.content)["error"]["code"] == "STORAGE_PROXY_UPSTREAM_UNAVAILABLE"

  @pytest.mark.asyncio
  async def test_reports_any_upstream_send_failure_as_502_not_only_http_errors(self, client: httpx.AsyncClient, storage: Storage) -> None:
    storage.response = RuntimeError("fetch failed")
    response = await client.get("/storage/sign/documents/co-1/a.pdf", headers=bearer())
    assert response.status_code == 502
    assert json.loads(response.content)["error"]["code"] == "STORAGE_PROXY_UPSTREAM_UNAVAILABLE"
    assert response.headers["access-control-allow-origin"]

  @pytest.mark.asyncio
  async def test_answers_cors_preflight_any_origin_the_authorization_header_allowed_never_credentials(self, client: httpx.AsyncClient) -> None:
    response = await client.options("/storage/upload/sign/documents/co-1/a.pdf")
    assert response.status_code == 204
    assert "PUT" in response.headers["access-control-allow-methods"]
    assert response.headers["access-control-allow-origin"] == "*"
    assert "Authorization" in response.headers["access-control-allow-headers"]
    assert "access-control-allow-credentials" not in response.headers

  # The token left the URL, so the URL alone no longer tells two callers apart: a cache keyed on it must never keep
  # a served document.
  @pytest.mark.asyncio
  async def test_never_lets_a_cache_keep_a_served_document_whatever_storage_says_about_caching(
    self, client: httpx.AsyncClient, session: AsyncSession, storage: Storage
  ) -> None:
    seeded = await seed_company(session)
    await document(session, seeded, "co-1/user-1/kvitto.pdf")
    storage.response = upstream(b"%PDF-1.4 bytes", headers={"content-type": "application/pdf", "cache-control": "public, max-age=3600", "etag": '"abc"'})
    served = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf", headers=bearer())
    assert served.status_code == 200
    assert served.headers["cache-control"] == "private, no-store"
    assert served.headers["vary"] == "Authorization"

    refused = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf")
    assert refused.status_code == 400
    assert refused.headers["cache-control"] == "private, no-store"

  @pytest.mark.asyncio
  async def test_never_allows_credentials_on_a_served_response_either(self, client: httpx.AsyncClient, storage: Storage) -> None:
    storage.response = upstream(b"%PDF-1.4 bytes")
    response = await client.get("/storage/sign/documents/co-1/user-1/kvitto.pdf", headers=bearer())
    assert response.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in response.headers
