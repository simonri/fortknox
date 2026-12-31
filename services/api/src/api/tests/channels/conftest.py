"""Shared pieces of the channels tests: a fake Resend REST API and the email extension's logger, and the connected
mailboxes' deployment, Google and rows."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies import trusted_origin
from api.integrations.registry import extension_registry
from api.mail import search_service, sending_domains
from api.mail.email_extension import email_extension
from api.mail.mail_extension import mail_extension
from api.settings import settings
from api.supplier_invoices.resend_inbound import ResendResult
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.channels.list_question_harness import Desk, make_desk
from api.tests.channels.whatsapp_harness import PHONE, Chat, Linked
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.import_export.backup_wire import Wire
from api.whatsapp.extension import whatsapp_inbox_extension
from api.whatsapp.phone_crypto import hash_phone
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Answer = ResendResult | Exception


class FakeResend:
  """resend_request answering what a case queued per operation; the last answer of an operation repeats."""

  def __init__(self) -> None:
    self.answers: dict[str, list[Answer]] = {"create": [], "get": [], "verify": [], "remove": []}
    self.calls: list[tuple[str, str | None, Any]] = []

  def on(self, operation: str, *answers: Answer) -> None:
    self.answers[operation] = list(answers)

  def called(self, operation: str) -> list[tuple[str | None, Any]]:
    return [(domain_id, body) for op, domain_id, body in self.calls if op == operation]

  async def request(self, method: str, path: str, *, json: Any = None, **_: Any) -> ResendResult:
    parts = path.strip("/").split("/")
    assert parts[0] == "domains", path
    operation = {("POST", 1): "create", ("GET", 2): "get", ("POST", 3): "verify", ("DELETE", 2): "remove"}[(method, len(parts))]
    assert operation != "verify" or parts[2] == "verify"
    self.calls.append((operation, parts[1] if len(parts) > 1 else None, json))
    queued = self.answers[operation]
    assert queued, f"unexpected Resend call: {method} {path}"
    answer = queued.pop(0) if len(queued) > 1 else queued[0]
    if isinstance(answer, Exception):
      raise answer
    return answer


@pytest.fixture
def resend(monkeypatch: pytest.MonkeyPatch) -> FakeResend:
  fake = FakeResend()
  monkeypatch.setattr(sending_domains, "resend_request", fake.request)
  monkeypatch.setattr(settings, "MAIL_FROM", "Fortknox <noreply@platform.example>")
  monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "inbox.platform.example")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.platform.example")
  return fake


@pytest.fixture
def domain_log(monkeypatch: pytest.MonkeyPatch) -> RecordingLog:
  recorder = RecordingLog()
  monkeypatch.setattr(sending_domains, "log", recorder)
  return recorder


@pytest.fixture
def email_registered() -> Iterator[None]:
  """The email extension in the registry for cases through the dispatcher: the core-only run does not load it."""
  if extension_registry.get(email_extension.id) is not None:
    yield
    return
  extension_registry.register(email_extension)
  try:
    yield
  finally:
    extension_registry.unregister(email_extension.id)


async def insert_domain(session: AsyncSession, company_id: UUID, **over: Any) -> dict[str, Any]:
  """A company_sending_domains row, as the server writes it (no session user: the tenant guard is off)."""
  values = {"company_id": company_id, "domain": "hansbolag.example", "status": "pending", "resend_domain_id": "rd_1", **over}
  async with session.begin_nested():
    user = await session.scalar(text("SELECT current_setting('app.user_id', true)"))
    await session.execute(text("SELECT set_config('app.user_id', '', true)"))
    columns = ", ".join(values)
    row = (
      await session.execute(text(f"INSERT INTO company_sending_domains ({columns}) VALUES ({', '.join(f':{c}' for c in values)}) RETURNING *"), values)
    ).mappings()
    inserted = dict(row.one())
    await session.execute(text("SELECT set_config('app.user_id', :u, true)"), {"u": user or ""})
  return inserted


async def domain_row(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  row = (await session.execute(text("SELECT * FROM company_sending_domains WHERE company_id = :c"), {"c": company_id})).mappings().one_or_none()
  return dict(row) if row is not None else None


# ── The connected mailboxes ───────────────────────────────────────────────────────────────────────────────────────

APP_URL = "https://app.example"
BRAND_ORIGIN = "https://books.partner.example"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  """Google's HTTP: the real clients, against answers queued here."""
  return Wire(monkeypatch)


@pytest.fixture
def mail_settings(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  """A hosted deployment with a Gmail client, open for everybody, whose only brand host is books.partner.example."""
  for name, value in {
    "FRONTEND_BASE_URL": APP_URL,
    "SELF_HOSTED": "false",
    "MAIL_TOKEN_ENCRYPTION_KEY": "22" * 32,
    "GOOGLE_MAIL_CLIENT_ID": "client-id",
    "GOOGLE_MAIL_CLIENT_SECRET": "client-secret",
    "GOOGLE_MAIL_CONNECT_COMPANY_IDS": "*",
  }.items():
    monkeypatch.setattr(settings, name, value)

  async def brand(host: str, **_: Any) -> Any:
    return SimpleNamespace(brand=SimpleNamespace(domain=host) if host == "books.partner.example" else None, lookup_failed=False)

  monkeypatch.setattr(trusted_origin, "resolve_brand_result_by_host", brand)
  return monkeypatch


@pytest.fixture
def mail_registered() -> Iterator[None]:
  if extension_registry.get(mail_extension.id) is not None:
    yield
    return
  extension_registry.register(mail_extension)
  try:
    yield
  finally:
    extension_registry.unregister(mail_extension.id)


@pytest.fixture
def whatsapp_registered() -> Iterator[None]:
  if extension_registry.get(whatsapp_inbox_extension.id) is not None:
    yield
    return
  extension_registry.register(whatsapp_inbox_extension)
  try:
    yield
  finally:
    extension_registry.unregister(whatsapp_inbox_extension.id)


@pytest.fixture
def whatsapp_settings(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  for name, value in {
    "WHATSAPP_ACCESS_TOKEN": "meta-token",
    "WHATSAPP_PHONE_NUMBER_ID": "123456",
    "WHATSAPP_APP_SECRET": "meta-app-secret",
    "WHATSAPP_VERIFY_TOKEN": "verify-me",
    "WHATSAPP_PHONE_HASH_KEY": "test-pepper",
    "WHATSAPP_PHONE_ENCRYPTION_KEY": "a" * 64,
    "WHATSAPP_PUBLIC_NUMBER": "",
    "COMPANY_QUESTIONS_COMPANY_IDS": "",
  }.items():
    monkeypatch.setattr(settings, name, value)
  return monkeypatch


@pytest_asyncio.fixture
async def chat(app: FastAPI, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Chat:
  return Chat(app, session, monkeypatch)


@pytest_asyncio.fixture
async def linked(chat: Chat) -> Linked:
  user = await insert_user(chat.session)
  companies = [await insert_company(chat.session, user, name=name) for name in ("Bolag A AB", "Bolag B AB")]
  for company in companies:
    await insert_company_member(chat.session, company, user, "owner")
  link = await chat.insert("whatsapp_phone_links", user_id=user, phone_hash=hash_phone(PHONE), phone_enc="enc", phone_masked="+46 70 *** ** 67")
  return Linked(chat, user, companies, link)


@pytest_asyncio.fixture
async def desk(whatsapp_registered: None, whatsapp_settings: pytest.MonkeyPatch, linked: Linked) -> Desk:
  """The question list, on for Bolag A AB; the linked person keeps the books of Bolag A AB and Bolag B AB."""
  return await make_desk(linked, whatsapp_settings)


@pytest.fixture
def own_mail_session(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
  """The mail search's own sessions are the test's."""

  @asynccontextmanager
  async def own_session() -> AsyncIterator[AsyncSession]:
    yield session

  monkeypatch.setattr(search_service, "own_session", own_session)


async def insert_connection(session: AsyncSession, company_id: UUID, connected_by: UUID | None, **over: Any) -> UUID:
  values = {
    "company_id": company_id,
    "connected_by": connected_by,
    "provider": "gmail",
    "email_address": "ekonomi@nordvik.se",
    "encrypted_refresh_token": "enc",
    "scopes": [GMAIL_SCOPE],
    "status": "active",
    **over,
  }
  statement = f"INSERT INTO mail_connections ({', '.join(values)}) VALUES ({', '.join(f':{c}' for c in values)}) RETURNING id"
  return (await session.execute(text(statement), values)).scalar_one()


async def connection_rows(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM mail_connections WHERE company_id = :c ORDER BY email_address"), {"c": company_id})
  return [dict(row) for row in rows.mappings()]


async def mail_audits(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM audit_log WHERE company_id = :c AND table_name = 'mail_connections'"), {"c": company_id})
  return [dict(row) for row in rows.mappings()]
