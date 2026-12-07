"""Accounted's src/app/api/account/delete/__tests__/route.test.ts and password/__tests__/route.test.ts against
POST /account/delete and POST /account/password, over the real app and database.

The erasure is the real anonymize_user_account + erase_user_personal_data; GoTrue's admin API is the in-memory
identity provider (the ban is `blocked`); the event bus (events module) and the mail-search seam (channels) are
recorders in place of their stubs, as the TS registered a listener and mocked the mail service.
"""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.auth.identity import Factor, IdentityError, InMemoryIdentityProvider
from api.auth.schemas import UserInfo
from api.common.route_context import request_user
from api.events import bus
from api.mail import service as mail_service
from api.mail.service import PreparedGrantRevocation
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member
from api.users import account
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SUB = "auth0|test-user"
EMAIL = "test@example.com"
STRONG_PASSWORD = "Str0ng!Passw0rd"


class Seams:
  def __init__(self) -> None:
    self.emitted: list[tuple[str, dict[str, Any]]] = []
    self.prepare: Any = None
    self.steps: list[str] = []


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch, idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> Seams:
  state = Seams()

  async def emit(ev: Any, *, session: Any) -> None:
    state.emitted.append((ev.type, ev.payload.to_wire()))

  async def prepare(user_id: Any) -> Any:
    if state.prepare is None:
      return None
    return await state.prepare(user_id)

  monkeypatch.setattr(bus.event_bus, "emit", emit)
  monkeypatch.setattr(mail_service, "prepare_grant_revocation", prepare)
  idp.add_user(SUB, EMAIL)
  return state


@pytest_asyncio.fixture
async def as_user(app: FastAPI) -> AsyncIterator[Any]:
  """Swap the request's verified token claims (app_metadata, amr) for one test."""
  previous = app.dependency_overrides[request_user]

  def use(info: UserInfo | None) -> None:
    app.dependency_overrides[request_user] = lambda: info

  yield use
  app.dependency_overrides[request_user] = previous


async def delete(client: httpx.AsyncClient, confirm: str = EMAIL) -> httpx.Response:
  return await client.post("/account/delete", json={"confirm_email": confirm})


async def anonymized(session: AsyncSession, user: User) -> bool:
  return bool((await session.execute(text("SELECT anonymized_at IS NOT NULL FROM profiles WHERE id = :u"), {"u": user.id})).scalar_one())


class TestDelete:
  async def test_returns_401_when_unauthenticated(self, client: httpx.AsyncClient, seams: Seams, as_user: Any) -> None:
    as_user(None)
    assert (await delete(client, "u@example.com")).status_code == 401

  async def test_returns_400_when_confirm_email_does_not_match(self, client: httpx.AsyncClient, seams: Seams) -> None:
    res = await delete(client, "wrong@example.com")
    assert res.status_code == 400
    assert "error" in res.json()

  async def test_returns_409_with_blockers_while_a_company_is_owned(self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User) -> None:
    company = await insert_company(session, user.id, name="Acme AB")
    await insert_company_member(session, company, user.id, "owner")
    res = await delete(client)
    assert res.status_code == 409
    assert res.json()["blockers"] == [{"id": str(company), "name": "Acme AB"}]

  async def test_anonymizes_bans_and_emits_the_event_on_the_happy_path(
    self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User, idp: InMemoryIdentityProvider
  ) -> None:
    res = await delete(client)
    assert res.status_code == 200
    assert res.json() == {"success": True}
    assert await anonymized(session, user)
    # Accounted banned the GoTrue row after its erasure wiped email, identities, factors and sessions; Fortknox
    # deletes the Auth0 user, which takes all of them.
    assert idp.calls_to("delete_user") == [(SUB, {})]
    assert SUB not in idp.users
    assert all(u.email != EMAIL for u in idp.users.values())
    assert len(seams.emitted) == 1
    assert seams.emitted[0][0] == "account.deleted"
    assert seams.emitted[0][1]["userId"] == str(user.id)


class TestDeleteErasureFollowUps:
  """The erasure gap fixes (auth.api.01 fix round): what leaves Auth0, the order of the irreversible steps, and the
  token that outlives the account."""

  async def test_blocks_and_scrubs_the_identity_when_the_delete_fails(
    self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User, idp: InMemoryIdentityProvider
  ) -> None:
    idp.users[SUB].user_metadata = {"full_name": "Test User"}
    idp.fail["delete_user"] = IdentityError("upstream", status=503)
    assert (await delete(client)).status_code == 200
    assert await anonymized(session, user)
    assert idp.users[SUB].blocked is True
    assert idp.users[SUB].user_metadata == {}

  async def test_a_failing_emit_does_not_roll_the_erasure_back(
    self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch, idp: InMemoryIdentityProvider
  ) -> None:
    async def boom(ev: Any, *, session: Any) -> None:
      raise RuntimeError("PortStub: events")

    monkeypatch.setattr(bus.event_bus, "emit", boom)
    res = await delete(client)
    assert res.status_code == 200
    assert res.json() == {"success": True}
    assert await anonymized(session, user)
    assert SUB not in idp.users

  async def test_the_identity_is_untouched_when_the_erasure_is_refused(
    self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User, idp: InMemoryIdentityProvider
  ) -> None:
    company = await insert_company(session, user.id)
    await insert_company_member(session, company, user.id, "owner")
    assert (await delete(client)).status_code == 409
    assert idp.calls_to("delete_user") == []
    assert idp.users[SUB].blocked is False

  async def test_the_same_token_is_refused_after_the_deletion_and_restores_nothing(
    self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User
  ) -> None:
    assert (await delete(client)).status_code == 200
    # The access token is still within its lifetime: the next request carries the same claims (email included).
    res = await client.post("/user/profile", json={"full_name": "Back Again"})
    assert res.status_code == 401
    row = (
      await session.execute(text("SELECT u.email, p.email AS pemail, p.full_name FROM users u JOIN profiles p ON p.id = u.id WHERE u.id = :u"), {"u": user.id})
    ).one()
    assert (row.email, row.pemail, row.full_name) == (None, None, None)

  async def test_the_address_can_sign_up_again(self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User) -> None:
    from api.users.service import user_service

    assert (await delete(client)).status_code == 200
    fresh = await user_service.get_or_create_by_sub(session, "auth0|new-signup", EMAIL)
    assert fresh.id != user.id
    assert fresh.email == EMAIL

  async def test_reads_the_address_from_the_identity_provider_when_the_token_has_none(
    self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User, as_user: Any
  ) -> None:
    # Auth0 access tokens carry no email unless the post-login Action adds it; users.email is then NULL too.
    await session.execute(text("UPDATE users SET email = NULL WHERE id = :u"), {"u": user.id})
    as_user(UserInfo(sub=SUB, email=None))
    res = await delete(client)
    assert res.status_code == 200
    assert await anonymized(session, user)


class TestDeleteMailboxGrants:
  def prepared(self, seams: Seams, *, revoke_error: Exception | None = None) -> list[str]:
    revoked: list[str] = []

    async def revoke() -> None:
      seams.steps.append("revoke")
      revoked.append("revoke")
      if revoke_error is not None:
        raise revoke_error

    async def prepare(user_id: Any) -> PreparedGrantRevocation:
      seams.steps.append("prepare")
      return PreparedGrantRevocation(revoke=revoke)

    seams.prepare = prepare
    return revoked

  async def test_reads_the_grants_before_the_erasure_and_revokes_them_after(
    self, client: httpx.AsyncClient, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    revoked = self.prepared(seams)
    real = account.anonymize_user_account

    async def erase(*args: Any, **kwargs: Any) -> None:
      seams.steps.append("erase")
      await real(*args, **kwargs)

    monkeypatch.setattr(account, "anonymize_user_account", erase)
    assert (await delete(client)).status_code == 200
    assert revoked == ["revoke"]
    assert seams.steps == ["prepare", "erase", "revoke"]

  async def test_revokes_nothing_when_the_erasure_is_refused(self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User) -> None:
    revoked = self.prepared(seams)
    company = await insert_company(session, user.id)
    await insert_company_member(session, company, user.id, "owner")
    assert (await delete(client)).status_code == 409
    assert revoked == []

  async def test_revokes_nothing_when_the_erasure_fails_for_any_other_reason(
    self, client: httpx.AsyncClient, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    revoked = self.prepared(seams)

    async def boom(*args: Any, **kwargs: Any) -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(account, "anonymize_user_account", boom)
    assert (await delete(client)).status_code == 500
    assert revoked == []

  async def test_reads_nothing_before_the_confirmation_email_matches(self, client: httpx.AsyncClient, seams: Seams) -> None:
    self.prepared(seams)
    assert (await delete(client, "right@example.com")).status_code == 400
    assert seams.steps == []

  async def test_still_erases_the_account_when_the_grants_cannot_be_read(
    self, client: httpx.AsyncClient, seams: Seams, session: AsyncSession, user: User
  ) -> None:
    async def failing(user_id: Any) -> None:
      raise RuntimeError("db down")

    seams.prepare = failing
    assert (await delete(client)).status_code == 200
    assert await anonymized(session, user)

  async def test_answers_success_when_google_cannot_be_reached(self, client: httpx.AsyncClient, seams: Seams) -> None:
    self.prepared(seams, revoke_error=RuntimeError("network"))
    assert (await delete(client)).status_code == 200


# ── password ─────────────────────────────────────────────────────────────────────────────────────────────────


def password_sets(idp: InMemoryIdentityProvider) -> list[dict[str, Any]]:
  return [args for _, args in idp.calls_to("update_user") if "password" in args]


def flag_flips(idp: InMemoryIdentityProvider) -> list[dict[str, Any]]:
  return [args for _, args in idp.calls_to("update_user") if "app_metadata" in args]


async def set_password(client: httpx.AsyncClient, password: str = STRONG_PASSWORD) -> httpx.Response:
  return await client.post("/account/password", json={"password": password})


def user_info(app_metadata: dict[str, Any], *, aal: str = "aal1") -> UserInfo:
  return UserInfo(sub=SUB, email=EMAIL, app_metadata=app_metadata, aal=aal)


class TestPassword:
  async def test_returns_401_when_unauthenticated(self, client: httpx.AsyncClient, seams: Seams, as_user: Any) -> None:
    as_user(None)
    assert (await set_password(client)).status_code == 401

  async def test_returns_400_when_password_is_too_weak(self, client: httpx.AsyncClient, seams: Seams) -> None:
    assert (await set_password(client, "weak")).status_code == 400

  async def test_first_time_set_writes_the_password_and_flips_the_flag(
    self, client: httpx.AsyncClient, seams: Seams, idp: InMemoryIdentityProvider, as_user: Any, session: AsyncSession, user: User
  ) -> None:
    idp.users[SUB].app_metadata = {"has_password": False, "bankid_linked": True}
    as_user(user_info({"has_password": False, "bankid_linked": True}))
    res = await set_password(client)
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is True
    assert password_sets(idp) == [{"password": STRONG_PASSWORD}]
    assert flag_flips(idp) == [{"app_metadata": {"has_password": True, "bankid_linked": True}}]
    assert (await session.execute(text("SELECT has_password FROM users WHERE id = :u"), {"u": user.id})).scalar_one() is True

  async def test_treats_unset_has_password_as_first_time_set(
    self, client: httpx.AsyncClient, seams: Seams, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    idp.users[SUB].factors = [Factor(id="f1", factor_type="totp", status="verified")]
    as_user(user_info({}, aal="aal2"))
    assert (await set_password(client)).status_code == 200
    assert password_sets(idp) == [{"password": STRONG_PASSWORD}]

  async def test_returns_400_and_skips_the_flag_flip_when_the_password_set_fails(
    self, client: httpx.AsyncClient, seams: Seams, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    as_user(user_info({"has_password": False}))
    idp.fail["update_user"] = IdentityError("Password too weak", status=400)
    res = await set_password(client)
    assert res.status_code == 400
    assert res.json()["error"] == "Något gick fel. Försök igen, och kontakta support om det fortsätter."
    assert flag_flips(idp) == []

  async def test_still_returns_success_when_the_flag_flip_fails(
    self, client: httpx.AsyncClient, seams: Seams, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    as_user(user_info({"has_password": False}))
    idp.fail["get_user"] = RuntimeError("admin down")
    res = await set_password(client)
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is True

  async def test_change_password_keeps_the_aal2_guard_and_flips_the_flag_with_siblings(
    self, client: httpx.AsyncClient, seams: Seams, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    idp.users[SUB].app_metadata = {"has_password": True, "provider": "email"}
    as_user(user_info({"has_password": True}))
    res = await set_password(client)
    assert res.status_code == 200
    assert password_sets(idp) == [{"password": STRONG_PASSWORD}]
    assert len(idp.calls_to("list_factors")) >= 1
    assert flag_flips(idp) == [{"app_metadata": {"has_password": True, "provider": "email"}}]

  async def test_returns_400_and_skips_the_flag_flip_when_the_provider_rejects_the_change(
    self, client: httpx.AsyncClient, seams: Seams, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    as_user(user_info({"has_password": True}))
    idp.fail["update_user"] = IdentityError("Password too similar to old", status=400)
    res = await set_password(client)
    assert res.status_code == 400
    assert res.json()["error"] == "Något gick fel. Försök igen, och kontakta support om det fortsätter."
    assert flag_flips(idp) == []

  async def test_surfaces_the_aal2_error_so_the_client_can_step_up(
    self, client: httpx.AsyncClient, seams: Seams, idp: InMemoryIdentityProvider, as_user: Any
  ) -> None:
    # A BankID-exempt user passes require_auth at AAL1; the change itself still needs AAL2 when a factor exists.
    idp.users[SUB].factors = [Factor(id="f1", factor_type="totp", status="verified")]
    as_user(user_info({"has_password": True, "bankid_linked": True}))
    res = await set_password(client)
    assert res.status_code == 400
    assert "AAL2" in res.json()["error"]
    assert password_sets(idp) == []
