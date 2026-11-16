"""Accounted's src/app/api/account/email/__tests__/route.test.ts against POST /account/email, over the real app.

GoTrue's updateUser (secure email change) is api.auth.email_change_request: "updateUser was called" is "a fresh pair
of confirmation mails went out and the pending change was (re)written on the users row", and an updateUser error is
the provider-side refusal it stands for (a verified factor below AAL2, an address another account holds, a failed
send). The pending state GoTrue kept on the auth user (new_email, email_change_sent_at) is the users row, so the
"claims fast path vs fresh getUser" pair of cases both read it there and never ask the identity provider.
channels' claim/release RPCs are recorders (the TS mocked supabase.rpc); tenancy's trusted origin is the double.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.auth.identity import Factor, InMemoryIdentityProvider
from api.auth.schemas import UserInfo
from api.common.route_context import request_user
from api.mailer.service import SendEmailResult
from api.models.user import User
from api.tests.auth.mail_doubles import Claims, Mailer
from api.tests.auth.tenancy_doubles import Tenancy
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SUB = "auth0|test-user"


@pytest_asyncio.fixture
async def as_user(app: FastAPI) -> Any:
  previous = app.dependency_overrides[request_user]

  def use(info: UserInfo | None) -> None:
    app.dependency_overrides[request_user] = lambda: info

  yield use
  app.dependency_overrides[request_user] = previous


@pytest_asyncio.fixture
async def signed_in(as_user: Any, user: User, session: AsyncSession, idp: InMemoryIdentityProvider, hosted: Any, tenancy: Tenancy, claims: Claims) -> Any:
  """The test user, signed in with `email` (old@testbrand.example unless a test says otherwise)."""

  async def use(email: str = "old@testbrand.example") -> None:
    await session.execute(text("UPDATE users SET email = :e WHERE id = :u"), {"e": email, "u": user.id})
    idp.add_user(SUB, email)
    as_user(UserInfo(sub=SUB, email=email))

  await use()
  return use


async def set_pending(session: AsyncSession, user: User, address: str, sent_ago: timedelta | None) -> None:
  await session.execute(
    text("UPDATE users SET email_change = :e, email_change_token_new = 'x', email_change_sent_at = :s WHERE id = :u"),
    {"e": address, "s": None if sent_ago is None else datetime.now(UTC) - sent_ago, "u": user.id},
  )


async def change(client: httpx.AsyncClient, address: str) -> httpx.Response:
  return await client.post("/account/email", json={"email": address})


def resent_to(mailer: Mailer) -> list[str]:
  return [str(m.to) for m in mailer.sent]


class TestChangeEmail:
  async def test_returns_401_when_unauthenticated(self, client: httpx.AsyncClient, as_user: Any) -> None:
    as_user(None)
    assert (await change(client, "new@testbrand.example")).status_code == 401

  async def test_returns_400_for_an_invalid_email(self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer) -> None:
    assert (await change(client, "not-an-email")).status_code == 400
    assert mailer.sent == []

  async def test_returns_400_when_the_new_email_equals_the_current_one(self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer) -> None:
    await signed_in("Old@Testbrand.example")
    res = await change(client, "old@testbrand.example")
    assert res.status_code == 400
    assert res.json()["error"] == "Det är redan din e-postadress."
    assert mailer.sent == []

  async def test_requests_the_change_with_a_callback_redirect(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, session: AsyncSession, user: User
  ) -> None:
    res = await change(client, "New@Testbrand.example")
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is True
    assert res.json()["data"]["pending_email"] == "new@testbrand.example"
    # One confirmation to each mailbox, both landing on /auth/callback?flow=email_change.
    assert resent_to(mailer) == ["new@testbrand.example", "old@testbrand.example"]
    for mail in mailer.sent:
      assert "https://app.example/auth/callback?flow=email_change&token_hash=" in (mail.text or "")
      assert "type=email_change" in (mail.text or "")
    row = (await session.execute(text("SELECT email, email_change FROM users WHERE id = :u"), {"u": user.id})).one()
    assert (row.email, row.email_change) == ("old@testbrand.example", "new@testbrand.example")

  async def test_short_circuits_a_repeat_request_while_the_pending_mails_are_fresh(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, session: AsyncSession, user: User
  ) -> None:
    await set_pending(session, user, "pending@testbrand.example", timedelta(minutes=1))
    res = await change(client, "Pending@Testbrand.example")
    assert res.status_code == 200
    assert res.json()["data"]["pending_email"] == "pending@testbrand.example"
    assert mailer.sent == []

  async def test_re_sends_when_the_pending_change_is_stale(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, session: AsyncSession, user: User
  ) -> None:
    await set_pending(session, user, "pending@testbrand.example", timedelta(hours=2))
    assert (await change(client, "pending@testbrand.example")).status_code == 200
    assert len(mailer.sent) == 2

  async def test_re_sends_when_the_pending_change_has_no_sent_timestamp(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, session: AsyncSession, user: User
  ) -> None:
    await set_pending(session, user, "pending@testbrand.example", None)
    assert (await change(client, "pending@testbrand.example")).status_code == 200
    assert len(mailer.sent) == 2

  async def test_reads_the_pending_state_without_the_session_claims_fresh_is_a_no_op(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, session: AsyncSession, user: User, idp: InMemoryIdentityProvider
  ) -> None:
    await set_pending(session, user, "pending@testbrand.example", timedelta(minutes=3))
    res = await change(client, "pending@testbrand.example")
    assert res.status_code == 200
    assert res.json()["data"]["resent"] is False
    assert mailer.sent == []

  async def test_reads_the_pending_state_without_the_session_claims_stale_re_sends(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, session: AsyncSession, user: User
  ) -> None:
    await set_pending(session, user, "pending@testbrand.example", timedelta(hours=2))
    res = await change(client, "pending@testbrand.example")
    assert res.status_code == 200
    assert res.json()["data"]["resent"] is True
    assert len(mailer.sent) == 2

  async def test_requests_a_different_address_even_while_another_change_is_pending_and_fresh(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, session: AsyncSession, user: User
  ) -> None:
    await set_pending(session, user, "pending@testbrand.example", timedelta(minutes=1))
    assert (await change(client, "other@testbrand.example")).status_code == 200
    assert resent_to(mailer)[0] == "other@testbrand.example"
    assert (await session.execute(text("SELECT email_change FROM users WHERE id = :u"), {"u": user.id})).scalar_one() == "other@testbrand.example"

  async def test_does_not_consult_the_identity_provider_for_the_pending_change(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, session: AsyncSession, user: User, idp: InMemoryIdentityProvider
  ) -> None:
    await set_pending(session, user, "pending@testbrand.example", timedelta(minutes=1))
    assert (await change(client, "pending@testbrand.example")).status_code == 200
    assert idp.calls_to("get_user") == []
    assert mailer.sent == []

  async def test_claims_the_address_atomically_before_sending(self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, claims: Claims) -> None:
    assert (await change(client, "new@testbrand.example")).status_code == 200
    assert claims.calls[0] == ("claim", {"email": "new@testbrand.example", "window_seconds": 30 * 60, "mails_sent_before": 0})
    assert len(mailer.sent) == 2
    assert "release" not in claims.names()

  async def test_answers_already_pending_without_sending_when_a_concurrent_request_holds_the_claim(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, claims: Claims
  ) -> None:
    claims.answer = False
    res = await change(client, "new@testbrand.example")
    assert res.status_code == 200
    assert res.json()["data"] == {"ok": True, "pending_email": "new@testbrand.example", "resent": False}
    assert mailer.sent == []

  async def test_proceeds_without_the_claim_when_the_rpc_itself_fails(self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, claims: Claims) -> None:
    claims.answer = RuntimeError("function does not exist")
    assert (await change(client, "new@testbrand.example")).status_code == 200
    assert len(mailer.sent) == 2
    assert "release" not in claims.names()

  async def test_releases_the_claim_when_the_change_is_refused(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, claims: Claims, idp: InMemoryIdentityProvider
  ) -> None:
    mailer.result = SendEmailResult(success=False, error="provider down")
    assert (await change(client, "new@testbrand.example")).status_code == 400
    assert "release" in claims.names()

  async def test_returns_409_when_the_address_already_belongs_to_another_account(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, idp: InMemoryIdentityProvider
  ) -> None:
    idp.add_user("auth0|someone-else", "taken@testbrand.example")
    res = await change(client, "taken@testbrand.example")
    assert res.status_code == 409
    assert res.json()["error"] == "E-postadressen används redan av ett annat konto."
    assert mailer.sent == []

  async def test_returns_400_and_surfaces_the_aal2_error_below_aal2_with_a_verified_factor(
    self, client: httpx.AsyncClient, signed_in: Any, mailer: Mailer, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    idp.users[SUB].factors = [Factor(id="f1", factor_type="totp", status="verified")]
    # A session that passed the step-up (an exemption) but is still AAL1: GoTrue's own guard refuses the change.
    as_user(UserInfo(sub=SUB, email="old@testbrand.example", app_metadata={"bankid_linked": True}))
    res = await change(client, "new@testbrand.example")
    assert res.status_code == 400
    assert "AAL2" in res.json()["error"]
    assert mailer.sent == []
