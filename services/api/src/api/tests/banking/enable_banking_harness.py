"""Shared pieces for the Enable Banking route tests (banking.api.03): the handler's ExtensionContext on the test
session, a recording logger and emitter (the TS's `ctx.log` and `ctx.emit` vi.fn()s), a raw Request, and the
capability gate and rate limiter the TS mocked (allowed by default)."""

import dataclasses
import json
from typing import Any
from uuid import UUID

import pytest
from api.auth.rate_limit_http import RateLimitResult
from api.integrations.context_factory import create_extension_context
from api.integrations.types import ExtensionContext
from api.mcp import service as connect
from api.open_banking import extension
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response


class RecordingLog:
  """`{ info: vi.fn(), warn: vi.fn(), error: vi.fn() }`: every call as (message, fields)."""

  def __init__(self) -> None:
    self.calls: dict[str, list[tuple[str, Any]]] = {"info": [], "warn": [], "error": []}

  def _record(self, level: str, message: str, *args: Any) -> None:
    self.calls[level].append((message, args[0] if args else None))

  def info(self, message: str, *args: Any) -> None:
    self._record("info", message, *args)

  def warn(self, message: str, *args: Any) -> None:
    self._record("warn", message, *args)

  def error(self, message: str, *args: Any) -> None:
    self._record("error", message, *args)


class RecordingEmit:
  """`emit: vi.fn()`: records each event (and an optional step label); raises `error` when set."""

  def __init__(self, steps: list[str] | None = None) -> None:
    self.events: list[Any] = []
    self.error: Exception | None = None
    self.steps = steps

  async def __call__(self, event: Any) -> None:
    if self.steps is not None:
      self.steps.append("emit")
    if self.error is not None:
      raise self.error
    self.events.append(event)

  def wire(self) -> list[dict[str, Any]]:
    return [{"type": e.type, "payload": e.payload.to_wire()} for e in self.events]


def make_ctx(
  session: AsyncSession, company: UUID | str, user_id: UUID | str, *, steps: list[str] | None = None
) -> tuple[ExtensionContext, RecordingLog, RecordingEmit]:
  ctx = create_extension_context(session, str(user_id), str(company), "enable-banking", "req_test")
  log = RecordingLog()
  emit = RecordingEmit(steps)
  return dataclasses.replace(ctx, log=log, emit=emit), log, emit


def without_company(ctx: ExtensionContext) -> ExtensionContext:
  return dataclasses.replace(ctx, company_id="")


def without_user(ctx: ExtensionContext) -> ExtensionContext:
  return dataclasses.replace(ctx, user_id="")


def make_request(
  method: str, path: str, body: Any = None, *, raw: bytes | None = None, host: str = "test.local", headers: dict[str, str] | None = None
) -> Request:
  """`new Request(url, { method, body: JSON.stringify(body) })`; `raw` sends bytes as they are."""
  payload = raw if raw is not None else json.dumps(body).encode()
  sent = False

  async def receive() -> dict[str, Any]:
    nonlocal sent
    if sent:
      return {"type": "http.disconnect"}
    sent = True
    return {"type": "http.request", "body": payload, "more_body": False}

  scope = {
    "type": "http",
    "method": method,
    "path": f"/extensions/ext/enable-banking{path}",
    "raw_path": f"/extensions/ext/enable-banking{path}".encode(),
    "query_string": b"",
    "headers": [(b"host", host.encode()), (b"content-type", b"application/json"), *((k.encode(), v.encode()) for k, v in (headers or {}).items())],
    "scheme": "https",
    "server": (host, 443),
  }
  return Request(scope, receive)


PERSON_HEADERS = {"x-forwarded-for": "203.0.113.7", "user-agent": "Mozilla/5.0 test"}
"""A request whose sender the bank can be told about (presentPerson)."""


def route(method: str, path: str) -> Any:
  found = next((r for r in extension.enable_banking_extension.api_routes or [] if r.method == method and r.path == path), None)
  assert found is not None, f"{method} {path} must be registered"
  return found.handler


def body_of(response: Response) -> Any:
  return json.loads(bytes(response.body))


class Gates:
  """requireCapability and checkRateLimit as the TS suites mocked them: allowed unless a case says otherwise."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.capability: Response | None = None
    self.rate_limit = RateLimitResult(ok=True)
    self.capability_calls: list[Any] = []
    self.rate_limit_calls: list[dict[str, Any]] = []

    async def require_capability(_session: Any, company_id: Any, key: str) -> Response | None:
      self.capability_calls.append((company_id, key))
      return self.capability

    async def check_rate_limit(**kwargs: Any) -> RateLimitResult:
      self.rate_limit_calls.append(kwargs)
      return self.rate_limit

    fake_if_stubbed(monkeypatch, connect, "bank_connector_mode", lambda company_id=None: None)
    monkeypatch.setattr(extension, "require_capability", require_capability)
    monkeypatch.setattr(extension, "check_rate_limit", check_rate_limit)


@pytest.fixture
def gates(monkeypatch: pytest.MonkeyPatch) -> Gates:
  return Gates(monkeypatch)
