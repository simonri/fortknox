"""The test kit of the arcim-migration route tests: a request, an extension context and stand-ins for the provider
client, as the TS tests mocked ../lib/provider-client. Handlers are called directly, as there; the real dispatcher and
the real client meet in test_arcim_routes_e2e.py."""

import inspect
import json
from collections.abc import Callable, Iterator
from datetime import date
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

import pytest
from api.integrations.registry import extension_registry
from api.migration_providers.extension import arcim_migration_extension
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

APP_URL = "https://app.example.test"
CALLBACK_PATH = "/extensions/ext/arcim-migration/callback"


@pytest.fixture
def arcim_registered() -> Iterator[None]:
  """arcim-migration in the extension registry for cases that go through the /extensions/ext dispatcher: the core-only
  run (FORTKNOX_INTEGRATIONS_ENABLED empty) does not load it."""
  if extension_registry.get(arcim_migration_extension.id) is not None:
    yield
    return
  extension_registry.register(arcim_migration_extension)
  try:
    yield
  finally:
    extension_registry.unregister(arcim_migration_extension.id)


class LogSpy:
  def __init__(self) -> None:
    self.lines: list[tuple[str, tuple[Any, ...]]] = []

  def __getattr__(self, level: str) -> Callable[..., None]:
    if level.startswith("_"):
      raise AttributeError(level)
    return lambda *args: self.lines.append((level, args))

  def of(self, level: str) -> list[tuple[Any, ...]]:
    return [args for at, args in self.lines if at == level]


class Settings:
  """The extension's settings, kept in memory."""

  def __init__(self) -> None:
    self.stored: dict[str, Any] = {}

  async def get(self, key: str = "settings") -> Any:
    return self.stored.get(key)

  async def set(self, key: str, value: Any) -> None:
    self.stored[key] = value

  async def clear(self, key: str) -> None:
    self.stored.pop(key, None)


class FakeSession:
  """For a handler whose every database call is replaced: it may only commit."""

  def __init__(self) -> None:
    self.commits = 0

  async def commit(self) -> None:
    self.commits += 1


def context(session: Any = None, *, user_id: Any = "user-1", company_id: Any = "company-1") -> Any:
  return SimpleNamespace(
    session=session if session is not None else FakeSession(),
    user_id=str(user_id),
    company_id=str(company_id),
    settings=Settings(),
    log=LogSpy(),
    request_id="req_test",
  )


def make_request(url: str, *, method: str = "GET", params: dict[str, str] | None = None, body: Any = None, headers: dict[str, str] | None = None) -> Request:
  parts = urlsplit(url)
  sent = {"host": parts.netloc, **({"content-type": "application/json"} if body is not None else {}), **(headers or {})}
  payload = b"" if body is None else json.dumps(body).encode()

  async def receive() -> dict[str, Any]:
    return {"type": "http.request", "body": payload, "more_body": False}

  scope = {
    "type": "http",
    "method": method,
    "scheme": parts.scheme,
    "server": (parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)),
    "path": parts.path,
    "query_string": (parts.query or urlencode(params or {})).encode(),
    "headers": [(k.lower().encode(), v.encode()) for k, v in sent.items()],
    "state": {"async_session": FakeSession()},
  }
  return Request(scope, receive)


def text_of(response: Response) -> str:
  return bytes(response.body).decode()


def json_of(response: Response) -> Any:
  return json.loads(text_of(response))


class Fake:
  """A replaced async function (or a sync one): what it answers and how it was called, without the session argument.
  An exception as an answer is raised; `once` queues answers ahead of the standing one."""

  def __init__(self, name: str, order: list[str], answer: Any = None) -> None:
    self.name, self.order, self.answer = name, order, answer
    self.once: list[Any] = []
    self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    args = args[1:] if args and (isinstance(args[0], FakeSession | AsyncSession)) else args
    self.calls.append((args, kwargs))
    self.order.append(self.name)
    answer = self.once.pop(0) if self.once else self.answer
    if isinstance(answer, BaseException):
      raise answer
    if callable(answer):
      answer = answer(*args, **kwargs)
      if inspect.isawaitable(answer):
        answer = await answer
    return answer

  @property
  def args(self) -> list[tuple[Any, ...]]:
    return [args for args, _ in self.calls]


class Fakes:
  """`fakes.patch(module, "name", answer)` replaces a function by a Fake, kept as `fakes.name`."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self._monkeypatch = monkeypatch
    self.order: list[str] = []

  def patch(self, module: Any, name: str, answer: Any = None) -> Fake:
    fake = Fake(name, self.order, answer)
    self._monkeypatch.setattr(module, name, fake)
    setattr(self, name, fake)
    return fake

  def __getattr__(self, name: str) -> Fake:
    raise AttributeError(name)


async def insert_row(session: AsyncSession, table: str, **row: Any) -> UUID:
  columns = list(row)
  statement = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) RETURNING id"
  return (await session.execute(text(statement), row)).scalar_one()


async def insert_consent(session: AsyncSession, company_id: UUID, *, provider: str = "fortnox", status: int = 1, **values: Any) -> str:
  return str(await insert_row(session, "provider_consents", company_id=company_id, provider=provider, status=status, name="gnubok-migration", **values))


async def insert_token(session: AsyncSession, consent_id: str, provider: str = "fortnox") -> None:
  statement = "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:c, :p, 'sealed')"
  await session.execute(text(statement), {"c": consent_id, "p": provider})


async def insert_sie_import(session: AsyncSession, company_id: UUID, user_id: UUID, *, status: str = "completed", **values: Any) -> str:
  row = {"filename": "bokforing.se", "file_hash": uuid4().hex, "sie_type": 4, **values}
  return str(await insert_row(session, "sie_imports", company_id=company_id, user_id=user_id, status=status, **row))


class ProviderApiError(Exception):
  """What a provider's client raises: the status and the body it answered."""

  def __init__(self, message: str, status_code: int, body: str = "") -> None:
    super().__init__(message)
    self.status_code = status_code
    self.body = body


def visma_module_refusal() -> ProviderApiError:
  """What Visma answers a company whose API module is not activated (prod, 2026-11-18)."""
  body = '{"ErrorCode":4002,"DeveloperErrorMessage":"ForbiddenRequestException - No access to module: api_standard","ErrorId":"x","Errors":[]}'
  return ProviderApiError("Visma API error: 403 Forbidden", 403, body)


async def insert_bare_invoice(session: AsyncSession, company_id: UUID, user_id: UUID, number: str) -> UUID:
  """An issued 1 250 kr invoice of 2026-09-01 as the pre-#1745 import left it: no rows, no VAT split."""
  customer = await insert_row(session, "customers", company_id=company_id, user_id=user_id, name="Synthetic customer", customer_type="swedish_business")
  return await insert_row(
    session,
    "invoices",
    company_id=company_id,
    user_id=user_id,
    customer_id=customer,
    invoice_number=number,
    document_type="invoice",
    invoice_date=date(2026, 9, 1),
    due_date=date(2026, 10, 1),
    currency="SEK",
    subtotal=1250,
    vat_amount=0,
    total=1250,
    vat_treatment="standard_25",
    vat_rate=None,
    status="sent",
  )
