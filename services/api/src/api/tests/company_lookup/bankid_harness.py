"""The BankID route tests' harness: TIC and the confirmation mail as spies, the identity provider in memory, the database real, and a
browser that holds a signed flow cookie."""

import time
from typing import Any, Literal
from urllib.parse import unquote
from uuid import UUID, uuid4

import pytest
from api.auth.bankid import encrypt_personal_number, hash_personal_number
from api.auth.identity import Identity, IdentityUser, InMemoryIdentityProvider
from api.auth.schemas import UserInfo
from api.common import fetch as fetch_module
from api.company_lookup.tic import bankid_client, bankid_routes, extension
from api.company_lookup.tic.bankid_confirmation_mail import BankIdConfirmationMail
from api.company_lookup.tic.bankid_flow_cookie import (
  BANKID_FLOW_COOKIE,
  BANKID_FLOW_ID_HEADER,
  BankIdFlowMode,
  BankIdFlowResult,
  BankIdFlowState,
  sign_bankid_flow,
  verify_bankid_flow,
)
from api.company_lookup.tic.bankid_types import BankIdUser
from api.company_lookup.tic.session_exchange import FakeSessionExchange
from api.integrations.types import ApiRouteDefinition
from api.models.user import User
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import make_request
from api.users.service import user_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

TEST_FLOW_ID = "flow-1"
TEST_SESSION_ID = "test-session"
ANNA: BankIdUser = {"personalNumber": "199001011234", "givenName": "Anna", "surname": "Andersson", "name": "Anna Andersson"}
# The one-time token the exchange mints is a fake's; every fake token starts with this.
FAKE_TOKEN = "fake-bankid-login-"


def now_ms() -> int:
  return int(time.time() * 1000)


def tic_session(**overrides: Any) -> dict[str, Any]:
  """A completed session as TIC collects it; an override of None leaves the key out."""
  return {k: v for k, v in {"sessionId": TEST_SESSION_ID, "status": "complete", "user": ANNA, **overrides}.items() if v is not None}


def flow_headers(
  mode: BankIdFlowMode, *, session_id: str = TEST_SESSION_ID, user_id: UUID | str = "user-1", result: BankIdFlowResult | None = None
) -> dict[str, str]:
  """What the browser that opened the flow sends: the signed cookie and the tab's flow id."""
  now = now_ms()
  value = sign_bankid_flow(
    BankIdFlowState(
      session_id=session_id,
      flow_id=TEST_FLOW_ID,
      mode=mode,
      user_id=str(user_id) if mode == "link" else None,
      started_at=now,
      expires_at=now + 60_000,
      result=result,
    )
  )
  return {"cookie": f"{BANKID_FLOW_COOKIE}={value}", BANKID_FLOW_ID_HEADER: TEST_FLOW_ID}


async def link_identity(session: AsyncSession, user_id: UUID, personal_number: str, *, verified: bool) -> None:
  await session.execute(
    text(
      """INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc, email_verified_at)
      VALUES (:u, :h, :e, CASE WHEN :verified THEN timestamptz '2026-01-01T00:00:00Z' END)"""
    ),
    {"u": user_id, "h": hash_personal_number(personal_number), "e": encrypt_personal_number(personal_number), "verified": verified},
  )


def route(method: str, path: str) -> ApiRouteDefinition:
  return next(r for r in extension.tic_extension.api_routes or [] if r.method == method and r.path == path)


def _flow_cookies(response: Response) -> list[str]:
  return [c for c in response.headers.getlist("set-cookie") if c.startswith(f"{BANKID_FLOW_COOKIE}=")]


def clears_flow(response: Response) -> bool:
  return any("Max-Age=0" in c for c in _flow_cookies(response))


def reissued_cookie(response: Response) -> str | None:
  return next((c for c in _flow_cookies(response) if "Max-Age=0" not in c), None)


def reissued_flow(response: Response) -> BankIdFlowState | None:
  """The flow a response re-issued, decoded and verified."""
  cookie = reissued_cookie(response)
  return verify_bankid_flow(unquote(cookie.removeprefix(f"{BANKID_FLOW_COOKIE}=").split(";")[0])) if cookie else None


class BankIdHarness:
  def __init__(self, session: AsyncSession, idp: InMemoryIdentityProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.idp = idp
    self.monkeypatch = monkeypatch
    self.signed_in: UserInfo | None = None
    self.start = AsyncSpy()
    self.poll = AsyncSpy()
    self.collect = AsyncSpy(tic_session())
    self.cancel = AsyncSpy()
    self.enrich = AsyncSpy({"status": "Failed"})
    self.enrichment_data = AsyncSpy()
    self.mail = AsyncSpy(BankIdConfirmationMail(ok=True))
    self.accept = AsyncSpy(True)
    self.exchange = FakeSessionExchange()
    for name, spy in {
      "start_bankid_auth": self.start,
      "poll_bankid_session": self.poll,
      "collect_bankid_result": self.collect,
      "cancel_bankid_session": self.cancel,
      "request_enrichment": self.enrich,
      "fetch_enrichment_data": self.enrichment_data,
    }.items():
      monkeypatch.setattr(bankid_client, name, spy)
    monkeypatch.setattr(bankid_routes, "send_bankid_signup_confirmation", self.mail)
    monkeypatch.setattr(bankid_routes, "record_signup_acceptances", self.accept)
    monkeypatch.setattr(bankid_routes, "bankid_session_exchange", lambda: self.exchange)
    monkeypatch.setattr(bankid_routes, "_start_cooldowns", {})

    async def request_user(_request: Any) -> UserInfo | None:
      return self.signed_in

    monkeypatch.setattr(bankid_routes, "request_user", request_user)
    monkeypatch.setattr(extension, "request_user", request_user)

  async def call(self, path: str, body: Any = None, *, headers: dict[str, str] | None = None, method: str = "POST", query: str = "") -> Response:
    request = make_request(method, path, body, headers=headers)
    request.scope["query_string"] = query.encode()
    request.state.async_session = self.session
    return await route(method, path).handler(request, None)

  def sign_in(self, user: User) -> None:
    self.signed_in = UserInfo(sub=user.auth0_sub, email=user.email, name=None, picture=None)

  async def account(
    self,
    email: str = "existing@example.com",
    *,
    link: Literal["verified", "pending"] | None = "verified",
    email_verified: bool = True,
    app_metadata: dict[str, Any] | None = None,
    google: bool = False,
    personal_number: str = ANNA["personalNumber"],
  ) -> User:
    """An account in both places, linked to `personal_number` (verified or pending) unless `link` is None."""
    sub = f"auth0|{uuid4().hex}"
    user = await user_service.get_or_create_by_sub(self.session, sub, email, email_verified=email_verified)
    identities = [Identity(provider="email", user_id=sub, email=email)]
    if google:
      identities.append(Identity(provider="google", user_id="google-1", email=email))
    self.idp.add_user(sub, email, email_verified=email_verified, app_metadata=app_metadata or {}, identities=identities)
    if link:
      await link_identity(self.session, user.id, personal_number, verified=link == "verified")
    return user

  async def pending_shell(self, email: str = "typed@example.com", **overrides: Any) -> User:
    """What a BankID signup leaves behind until the mail is followed."""
    return await self.account(
      email, **{"link": "pending", "email_verified": False, "app_metadata": {"bankid_pending": True, "has_password": False}, **overrides}
    )

  async def identities(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM bankid_identities ORDER BY linked_at"))
    return [dict(row) for row in rows.mappings()]

  async def user_ids(self) -> list[UUID]:
    return list((await self.session.execute(text("SELECT id FROM users"))).scalars())

  async def spent(self) -> list[str]:
    return list((await self.session.execute(text("SELECT session_id FROM bankid_consumed_sessions"))).scalars())

  async def spend(self, session_id: str = TEST_SESSION_ID) -> None:
    await self.session.execute(text("INSERT INTO bankid_consumed_sessions (session_id) VALUES (:s)"), {"s": session_id})

  async def refuse(self, operation: Literal["INSERT", "DELETE"], table: str) -> None:
    """The database refuses the operation on the table, for the rest of the test."""
    await self.session.execute(text("CREATE OR REPLACE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'boom'; END $$"))
    await self.session.execute(text(f"CREATE TRIGGER refuse BEFORE {operation} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse()"))

  def provider_calls(self, method: str) -> list[tuple[str, dict[str, Any]]]:
    return [(sub, args) for name, sub, args in self.idp.calls if name == method]

  def provider_user(self, user: User) -> IdentityUser:
    return self.idp.users[user.auth0_sub]


@pytest.fixture
def bankid(session: AsyncSession, idp: InMemoryIdentityProvider, monkeypatch: pytest.MonkeyPatch) -> BankIdHarness:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "a" * 64)

  async def no_network(url: str, *_args: Any, **_kwargs: Any) -> None:
    raise AssertionError(f"a BankID test reached for {url}")

  monkeypatch.setattr(fetch_module, "fetch", no_network)
  return BankIdHarness(session, idp, monkeypatch)
