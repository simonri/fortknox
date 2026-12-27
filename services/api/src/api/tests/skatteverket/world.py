"""The Skatteverket cron tests' world: the crons run against the migrated database, and only Skatteverket itself is faked,
at the one `fetch` every call goes through."""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from api.common import fetch as fetch_module
from api.companies import branding, trusted_origin
from api.companies.branding import BrandLookup
from api.integrations.registry import extension_registry
from api.mailer import service as mailer_service
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.notifications import service as notifications
from api.settings import settings
from api.skatteverket import api_client, jobs, token_store
from api.skatteverket.system_auth import token_provider
from api.skatteverket.token_store import SkatteverketTokens
from api.tests.auth.tenancy_doubles import make_brand
from api.tests.salary.conftest import insert_row
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class Call:
  method: str
  path: str
  query: dict[str, str]
  headers: dict[str, str]
  body: str | None


type Handler = Callable[[Call], httpx.Response | Awaitable[httpx.Response]]


def answer(body: Any = None, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
  """A Skatteverket answer: JSON, or the text as it is."""
  if isinstance(body, str) or body is None:
    return httpx.Response(status, text=body or "", headers=headers)
  return httpx.Response(status, json=body, headers=headers)


@dataclass
class FakeSkatteverket:
  """Answers by path fragment, last registered first; an unexpected call fails the test."""

  calls: list[Call] = field(default_factory=list)
  handlers: list[tuple[str, Handler]] = field(default_factory=list)

  def on(self, fragment: str, reply: httpx.Response | Handler | Exception) -> None:
    def respond(call: Call) -> httpx.Response | Awaitable[httpx.Response]:
      if isinstance(reply, Exception):
        raise reply
      if isinstance(reply, httpx.Response):
        return httpx.Response(reply.status_code, content=reply.content, headers=reply.headers)
      return reply(call)

    self.handlers.insert(0, (fragment, respond))

  def to(self, fragment: str) -> list[Call]:
    return [call for call in self.calls if fragment in call.path]

  async def fetch(self, url: str, init: dict[str, Any] | None = None) -> httpx.Response:
    init = init or {}
    parts = urlsplit(url)
    call = Call(init.get("method") or "GET", parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}, dict(init.get("headers") or {}), init.get("body"))
    self.calls.append(call)
    for fragment, handler in self.handlers:
      if fragment in call.path:
        response = handler(call)
        return await response if isinstance(response, Awaitable) else response
    raise AssertionError(f"unexpected call to Skatteverket: {call.method} {call.path}")


_LEVEL_NAMES = {20: "info", 30: "warning", 40: "error"}


class RunLog:
  """The cron's structlog logger: records (level, event, fields)."""

  def __init__(self) -> None:
    self.lines: list[tuple[str, str, dict[str, Any]]] = []

  def bind(self, **_: Any) -> "RunLog":
    return self

  def __getattr__(self, level: str) -> Callable[..., None]:
    if level == "log":  # api.common.logger writes `log(level, event, **record)`
      return lambda number, event, *_args, **fields: self.lines.append((_LEVEL_NAMES.get(number, str(number)), event, fields))
    return lambda event, *_args, **fields: self.lines.append((level, event, fields))

  def of(self, level: str) -> list[tuple[str, dict[str, Any]]]:
    return [(event, fields) for lvl, event, fields in self.lines if lvl == level]


class Mailbox:
  """The mailer: records every mail and answers `error`, or raises it."""

  def __init__(self) -> None:
    self.sent: list[SendEmailOptions] = []
    self.error: str | Exception | None = None

  def is_configured(self) -> bool:
    return True

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    if isinstance(self.error, Exception):
      raise self.error
    self.sent.append(options)
    return SendEmailResult(success=self.error is None, error=self.error)


class World:
  def __init__(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.user = user
    self.monkeypatch = monkeypatch
    self.skv = FakeSkatteverket()
    self.log = RunLog()
    monkeypatch.setattr(fetch_module, "fetch", self.skv.fetch)
    monkeypatch.setattr("api.common.cron_context.structlog.get_logger", lambda *_a, **_k: self.log)
    monkeypatch.setattr(extension_registry, "get", lambda ext_id: {"id": ext_id})
    monkeypatch.setattr(jobs, "AsyncSessionMaker", self.open_session)

    async def no_wait() -> None:
      return None

    monkeypatch.setattr(api_client, "_enforce_rate_limit", no_wait)
    self.mail = Mailbox()
    monkeypatch.setattr(mailer_service, "get_email_service", lambda: self.mail)

    # channels owns resolve_member_email (a PortStub until it lands).
    async def member_email(_session: Any, _company_id: Any, user_id: Any) -> str:
      return f"{user_id}@example.com"

    monkeypatch.setattr(notifications, "resolve_member_email", member_email)
    self.configure(
      SKATTEVERKET_ENABLED="true",
      SKATTEVERKET_TOKEN_ENCRYPTION_KEY="test-key",
      SKATTEVERKET_APIGW_CLIENT_ID="gw-id",
      SKATTEVERKET_APIGW_CLIENT_SECRET="gw-secret",
      SKATTEVERKET_OAUTH2_CLIENT_ID="oauth-id",
      SKATTEVERKET_OAUTH2_CLIENT_SECRET="oauth-secret",
    )
    token_provider.reset_system_token_cache_for_tests()

  def configure(self, **values: str) -> None:
    for name, value in values.items():
      self.monkeypatch.setattr(settings, name, value)

  def system_auth(self, mode: str) -> None:
    self.configure(SKATTEVERKET_SYSTEM_AUTH_MODE=mode, SKATTEVERKET_SYSTEM_AUTH_MECHANISM="stub")

  @asynccontextmanager
  async def open_session(self) -> AsyncIterator[AsyncSession]:
    yield self.session

  async def insert(self, table: str, **values: Any) -> str:
    return str(await insert_row(self.session, table, values))

  async def company(self, org_number: str, *, name: str = "Acme AB", entity_type: str = "aktiebolag", user_id: UUID | None = None) -> str:
    """A company whose settings answer for the org number (10 digits)."""
    company_id = await make_company(self.session, user_id or self.user.id, name=name, entity_type=entity_type, active=False)
    await self.session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, org_number, entity_type) VALUES (:u, :c, :o, :e)
        ON CONFLICT (company_id) DO UPDATE SET org_number = EXCLUDED.org_number, entity_type = EXCLUDED.entity_type
      """),
      {"u": user_id or self.user.id, "c": company_id, "o": org_number, "e": entity_type},
    )
    return str(company_id)

  def brand(self, domain: str) -> None:
    """A byrå's own domain for the app, as tenancy resolves it (it reads the brands on a session of its own)."""

    async def by_host(host: str, *_: Any, **__: Any) -> BrandLookup:
      return BrandLookup(make_brand(domain=domain) if host == domain else None, False)

    self.monkeypatch.setattr(branding, "resolve_brand_result_by_host", by_host)
    self.monkeypatch.setattr(trusted_origin, "resolve_brand_result_by_host", by_host)

  async def connection(
    self,
    company_id: str,
    org_number: str,
    lasombud: str = "granted",
    moms: str = "granted",
    status: str = "verified",
    created_at: str = "2026-07-01T08:00:00+00:00",
  ) -> None:
    """The company's ombud connection row. `org_number` in 12 digits; opted in before the 2026-07-19 grants by default."""
    await self.session.execute(
      text("""
        INSERT INTO skatteverket_company_connections (company_id, environment, org_number, status, lasombud_status, moms_ombud_status, created_at)
        VALUES (:c, 'test', :o, :s, :l, :m, :at)
      """),
      {"c": company_id, "o": org_number, "s": status, "l": lasombud, "m": moms, "at": datetime.fromisoformat(created_at)},
    )

  async def connection_row(self, company_id: str) -> dict[str, Any]:
    result = await self.session.execute(text("SELECT * FROM skatteverket_company_connections WHERE company_id = :c"), {"c": company_id})
    return dict(result.mappings().one())

  async def token(self, company_id: str, *, user_id: UUID | None = None, status: str = "active", expires_in_ms: int = 3_600_000, refresh_count: int = 0) -> str:
    """A stored BankID token of the user for the company; answers its row id."""
    owner = user_id or self.user.id
    tokens = SkatteverketTokens(f"access-{company_id}", "refresh", round(datetime.now(UTC).timestamp() * 1000) + expires_in_ms, refresh_count, "agd ska")
    row_id = await token_store.store_tokens(self.session, owner, tokens, company_id)
    await self.session.execute(text("UPDATE skatteverket_tokens SET status = :s WHERE id = :id"), {"s": status, "id": row_id})
    return row_id

  async def token_row(self, company_id: str) -> dict[str, Any] | None:
    row = (await self.session.execute(text("SELECT * FROM skatteverket_tokens WHERE company_id = :c"), {"c": company_id})).mappings().first()
    return dict(row) if row else None

  async def own_read(
    self, company_id: str, org_number: str, endpoint: str = "skattekonto/saldo", *, on: str = "2026-11-09T14:00:00+00:00", user_id: UUID | None = None
  ) -> None:
    """An audited read on a person's own BankID session: ownership proof of the number."""
    await self.session.execute(
      text("""
        INSERT INTO skatteverket_api_audit_log (company_id, user_id, endpoint, ag_registered_id, outcome, response_status, auth_mode, created_at)
        VALUES (:c, :u, :e, :o, 'ok', 200, 'user', :at)
      """),
      {"c": company_id, "u": user_id or self.user.id, "e": endpoint, "o": org_number, "at": datetime.fromisoformat(on)},
    )

  async def audit(self, company_id: str) -> list[dict[str, Any]]:
    result = await self.session.execute(text("SELECT * FROM skatteverket_api_audit_log WHERE company_id = :c ORDER BY created_at, id"), {"c": company_id})
    return [dict(row) for row in result.mappings()]

  async def extension_value(self, company_id: str, key: str) -> Any:
    result = await self.session.execute(
      text("SELECT value FROM extension_data WHERE company_id = :c AND extension_id = 'skatteverket' AND key = :k"), {"c": company_id, "k": key}
    )
    return result.scalar_one_or_none()

  async def put_extension_value(self, company_id: str, key: str, value: Any, *, user_id: UUID | None = None, row_id: str | None = None) -> None:
    await self.session.execute(
      text("""
        INSERT INTO extension_data (id, user_id, company_id, extension_id, key, value, updated_at)
        VALUES (:id, :u, :c, 'skatteverket', :k, CAST(:v AS jsonb), now() - interval '1 day')
        ON CONFLICT (company_id, extension_id, key) DO UPDATE SET value = EXCLUDED.value
      """),
      {"id": row_id or uuid4(), "u": user_id or self.user.id, "c": company_id, "k": key, "v": json.dumps(value)},
    )


def ago(**delta: float) -> str:
  return (datetime.now(UTC) - timedelta(**delta)).isoformat()


class Clock:
  """A cron's own clock, moved by the test. Starts a quarter past a UTC hour that opens no six-hour window."""

  def __init__(self, at: str = "2026-06-01T10:15:00+00:00") -> None:
    self.set(at)

  def set(self, at: str) -> None:
    self.ms = datetime.fromisoformat(at).timestamp() * 1000

  def __call__(self) -> float:
    return self.ms
