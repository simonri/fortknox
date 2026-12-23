"""Shared pieces for the invoice-inbox route tests (purchasing.api.02): the handler's ExtensionContext on the test
session with a recording logger and emitter (the TS buildCtx's vi.fn()s), raw Requests as createMockRequest built
them (the `_id` path param in the query string, as the dispatcher passes it), and the inbox quota the TS mocked
(allowed by default)."""

import dataclasses
import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

import pytest
from api.integrations.context_factory import create_extension_context
from api.integrations.registry import extension_registry
from api.integrations.types import ExtensionContext
from api.rate_limit import inbox as inbox_rate_limit
from api.rate_limit.inbox import InboxLimitResult
from api.supplier_invoices.inbox_extension import invoice_inbox_extension
from api.tests.banking.enable_banking_harness import RecordingEmit, RecordingLog
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

__all__ = ["Quota", "RecordingEmit", "RecordingLog", "body_of", "invoice_inbox_registered", "make_ctx", "make_request", "route"]


def make_ctx(session: AsyncSession, company: UUID | str, user_id: UUID | str) -> tuple[ExtensionContext, RecordingLog, RecordingEmit]:
  ctx = create_extension_context(session, str(user_id), str(company), "invoice-inbox", "req_test")
  log = RecordingLog()
  emit = RecordingEmit()
  return dataclasses.replace(ctx, log=log, emit=emit), log, emit


def make_request(
  method: str,
  path: str,
  body: Any = None,
  *,
  query: dict[str, str] | None = None,
  raw: bytes | None = None,
  content_type: str = "application/json",
  headers: dict[str, str] | None = None,
  state: dict[str, Any] | None = None,
) -> Request:
  """createMockRequest(path, { method, body, searchParams }): `body` is sent as JSON unless `raw` is given."""
  if raw is not None:
    payload = raw
  elif body is None:
    payload = b""
  else:
    payload = json.dumps(body).encode()
  sent = False

  async def receive() -> dict[str, Any]:
    nonlocal sent
    if sent:
      return {"type": "http.disconnect"}
    sent = True
    return {"type": "http.request", "body": payload, "more_body": False}

  full = f"/extensions/ext/invoice-inbox{path}"
  scope = {
    "type": "http",
    "method": method,
    "path": full,
    "raw_path": full.encode(),
    "query_string": urlencode(query or {}).encode(),
    "headers": [(b"host", b"test.local"), (b"content-type", content_type.encode())] + [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    "scheme": "https",
    "server": ("test.local", 443),
    "state": dict(state or {}),
  }
  return Request(scope, receive)


def multipart_request(path: str, fields: dict[str, str | tuple[str, bytes, str]], *, query: dict[str, str] | None = None) -> Request:
  """`new Request(url, { method: 'POST', body: formData })`: a field is a string, or (filename, bytes, type) for a
  File."""
  boundary = "----fortknoxtestboundary"
  parts: list[bytes] = []
  for name, value in fields.items():
    if isinstance(value, tuple):
      filename, data, content_type = value
      head = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
      parts.append(head.encode() + data + b"\r\n")
    else:
      parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
  raw = b"".join(parts) + f"--{boundary}--\r\n".encode()
  return make_request("POST", path, raw=raw, query=query, content_type=f"multipart/form-data; boundary={boundary}")


def route(method: str, path: str) -> Any:
  found = next((r for r in invoice_inbox_extension.api_routes or [] if r.method == method and r.path == path), None)
  assert found is not None, f"{method} {path} must be registered"
  return found.handler


def body_of(response: Response) -> Any:
  return json.loads(bytes(response.body))


class Quota:
  """checkInboxUploadRateLimit as the TS suites mocked it: allowed unless a case says otherwise."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.result = InboxLimitResult(ok=True)
    # Answers for the first calls (mockResolvedValueOnce), before `result`.
    self.results: list[InboxLimitResult] = []
    self.calls: list[Any] = []

    async def check(_sessionmaker: Any, company_id: Any, *, ctx: Any) -> InboxLimitResult:
      self.calls.append(company_id)
      return self.results.pop(0) if self.results else self.result

    monkeypatch.setattr(inbox_rate_limit, "check_inbox_upload_rate_limit", check)


@pytest.fixture
def quota(monkeypatch: pytest.MonkeyPatch) -> Quota:
  return Quota(monkeypatch)


@pytest.fixture
def invoice_inbox_registered() -> Iterator[None]:
  """invoice-inbox in the extension registry for cases that go through the /extensions/ext dispatcher: the core-only
  run (FORTKNOX_INTEGRATIONS_ENABLED empty) does not load it."""
  if extension_registry.get(invoice_inbox_extension.id) is not None:
    yield
    return
  extension_registry.register(invoice_inbox_extension)
  try:
    yield
  finally:
    extension_registry.unregister(invoice_inbox_extension.id)
