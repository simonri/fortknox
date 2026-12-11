"""Ports of the team route tests:

- src/app/api/team/accept/__tests__/route.test.ts (28; single-use.test.ts is test_team_accept_single_use.py)
- src/app/api/team/invite/__tests__/route.test.ts (18)
- src/app/api/team/invite/[id]/__tests__/route.test.ts (13)
- src/app/api/team/members/__tests__/route.test.ts (8)
- src/app/api/team/members/[id]/__tests__/route.test.ts (27)

Accounted queued service-client responses; here teams, memberships and invitations are rows in the migrated
database and each case asserts the rows the route left behind where the TS asserted the calls it made. As in the TS,
the invite token, its expiry, the mail service and the team brand lookup are replaced, and getBranding answers
Accounted's values (api.tests.platform.mail_fakes). The auth stubs the routes reach (hashInviteToken) and
check_email_exists are faked only while they are stubs.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth import service as auth_service
from api.common.route_context import request_user
from api.companies import service as companies
from api.mail import service as mail_service
from api.mailer import send_invite
from api.mailer import service as mailer_service
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.tests.platform.mail_fakes import accounted_branding, make_brand  # noqa: F401 - the fixture
from api.tests.tenancy.conftest import fake_while_stubbed, make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_branding")]

FUTURE = datetime(2099, 1, 8, tzinfo=UTC)
PAST = datetime(2020, 1, 1, tzinfo=UTC)


def sha256_hex(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Fakes:
  configured: bool = True
  result: SendEmailResult = field(default_factory=lambda: SendEmailResult(success=True, message_id="msg-1"))
  sent: list[SendEmailOptions] = field(default_factory=list)
  brand: Any = None
  brand_calls: list[Any] = field(default_factory=list)
  email_exists: bool = True


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  fake = Fakes()

  class Service:
    def is_configured(self) -> bool:
      return fake.configured

    async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
      fake.sent.append(options)
      return fake.result

  async def brand_for_team(team_id: Any) -> Any:
    fake.brand_calls.append(team_id)
    return fake.brand

  async def check_email_exists(session: AsyncSession, email: str) -> bool:
    return fake.email_exists

  monkeypatch.setattr(send_invite, "get_email_service", lambda: Service())
  monkeypatch.setattr(mailer_service, "get_email_service", lambda: Service())
  monkeypatch.setattr(companies, "resolve_brand_for_team", brand_for_team)
  monkeypatch.setattr(auth_service, "generate_invite_token", lambda: ("gnubok_inv_test-token", "hash-test-token"))
  monkeypatch.setattr(auth_service, "get_invite_expiry", lambda: FUTURE)
  fake_while_stubbed(monkeypatch, auth_service, "hash_invite_token", sha256_hex, "x")
  monkeypatch.setattr(mail_service, "check_email_exists", check_email_exists)
  return fake


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def add_profile(session: AsyncSession, user_id: UUID, email: str) -> None:
  await session.execute(
    text("INSERT INTO profiles (id, email) VALUES (:id, :e) ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email"), {"id": user_id, "e": email}
  )


async def add_user(session: AsyncSession, email: str) -> UUID:
  user_id = await insert_user(session)
  await add_profile(session, user_id, email)
  return user_id


async def add_team(session: AsyncSession, created_by: UUID, *, kind: str = "byra", name: str = "Siffran AB", created_at: datetime | None = None) -> UUID:
  team_id = uuid4()
  await session.execute(
    text("INSERT INTO teams (id, name, created_by, kind, created_at) VALUES (:id, :n, :u, :k, :c)"),
    {"id": team_id, "n": name, "u": created_by, "k": kind, "c": created_at or datetime(2026, 1, 1, tzinfo=UTC)},
  )
  return team_id


async def add_member(session: AsyncSession, team_id: UUID, user_id: UUID, role: str, *, joined_at: datetime | None = None) -> UUID:
  return (
    await session.execute(
      text("INSERT INTO team_members (team_id, user_id, role, joined_at) VALUES (:t, :u, :r, :j) RETURNING id"),
      {"t": team_id, "u": user_id, "r": role, "j": joined_at or datetime(2026, 1, 1, tzinfo=UTC)},
    )
  ).scalar_one()


async def add_team_invite(
  session: AsyncSession,
  team_id: UUID,
  invited_by: UUID,
  *,
  email: str = "konsult@byra.se",
  role: str = "member",
  status: str = "pending",
  expires_at: datetime = FUTURE,
  token: str = "abc",
) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO team_invitations (team_id, email, role, token_hash, invited_by, status, expires_at)
        VALUES (:t, :e, :r, :h, :u, :s, :x) RETURNING id
      """),
      {"t": team_id, "e": email, "r": role, "h": sha256_hex(token), "u": invited_by, "s": status, "x": expires_at},
    )
  ).scalar_one()


async def add_company_invite(
  session: AsyncSession,
  company_id: UUID,
  invited_by: UUID,
  *,
  email: str = "test@example.com",
  role: str = "member",
  status: str = "pending",
  expires_at: datetime = FUTURE,
  token: str = "abc",
) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, status, expires_at)
        VALUES (:c, :e, :r, :h, :u, :s, :x) RETURNING id
      """),
      {"c": company_id, "e": email, "r": role, "h": sha256_hex(token), "u": invited_by, "s": status, "x": expires_at},
    )
  ).scalar_one()


async def one(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).one_or_none()


async def active_company(session: AsyncSession, user_id: UUID) -> Any:
  return (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user_id})).scalar_one_or_none()


# ── /team/accept ─────────────────────────────────────────────────────────────────────────────────────────────


class TestAcceptCompanyInvite:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/team/accept", json={"token": "abc"})).status_code == 401

  async def test_returns_400_when_the_token_is_missing(self, client: httpx.AsyncClient) -> None:
    response = await client.post("/team/accept", json={})
    assert response.status_code == 400
    assert "Token" in response.json()["error"]

  async def test_accepts_a_valid_company_invite(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    owner = await add_user(session, "owner@acme.se")
    company_id = await make_company(session, owner, active=False)
    invite_id = await add_company_invite(session, company_id, owner, email="TEST@example.com")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 200
    assert response.json()["data"] == {"type": "company", "companyId": str(company_id)}
    member = await one(session, "SELECT role, source FROM company_members WHERE company_id = :c AND user_id = :u", c=company_id, u=user.id)
    assert (member.role, member.source) == ("member", "direct")
    assert await active_company(session, user.id) == company_id
    assert (await one(session, "SELECT status FROM company_invitations WHERE id = :i", i=invite_id)).status == "accepted"

  async def test_returns_403_when_the_invite_email_does_not_match_the_user(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    owner = await add_user(session, "owner@acme.se")
    company_id = await make_company(session, owner, active=False)
    await add_company_invite(session, company_id, owner, email="someone-else@acme.se")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 403
    assert "matchar inte" in response.json()["error"]

  async def test_returns_410_for_an_expired_company_invite_marks_it_expired_and_adds_no_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    owner = await add_user(session, "owner@acme.se")
    company_id = await make_company(session, owner, active=False)
    invite_id = await add_company_invite(session, company_id, owner, expires_at=PAST)
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 410
    assert response.json()["error"] == "Inbjudan har gått ut."
    assert await one(session, "SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u", c=company_id, u=user.id) is None
    assert (await one(session, "SELECT status FROM company_invitations WHERE id = :i", i=invite_id)).status == "expired"


class TestAcceptTeamInvite:
  async def byra(self, session: AsyncSession, **invite: Any) -> tuple[UUID, UUID, UUID]:
    admin = await add_user(session, "admin@byra.se")
    team_id = await add_team(session, admin, kind=invite.pop("kind", "byra"), name=invite.pop("name", "Siffran AB"))
    await add_member(session, team_id, admin, "owner")
    invite_id = await add_team_invite(session, team_id, admin, email=invite.pop("email", "test@example.com"), **invite)
    return admin, team_id, invite_id

  async def test_accepts_a_valid_byra_invite_and_points_a_company_less_user_at_a_team_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    admin, team_id, invite_id = await self.byra(session)
    client_company = await make_company(session, admin, active=False, team_id=team_id)
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 200
    assert response.json()["data"] == {"type": "team", "teamId": str(team_id), "teamName": "Siffran AB"}
    # The membership row is what triggers the DB-side company sync.
    assert (await one(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team_id, u=user.id)).role == "member"
    assert await active_company(session, user.id) == client_company
    assert (await one(session, "SELECT status FROM team_invitations WHERE id = :i", i=invite_id)).status == "accepted"

  async def test_never_hijacks_an_existing_active_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    own_firma = await make_company(session, user, name="Min firma")
    admin, team_id, _ = await self.byra(session)
    await make_company(session, admin, active=False, team_id=team_id)
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 200
    assert await active_company(session, user.id) == own_firma

  async def test_never_mints_a_team_owner_from_an_invitation_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # A hand-edited row: team_invitations_role_check refuses an owner invitation at the pin, so the test transaction
    # lifts it to write one (rolled back with the test).
    await session.execute(text("ALTER TABLE team_invitations DROP CONSTRAINT team_invitations_role_check"))
    _, team_id, _ = await self.byra(session, role="owner")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 200
    assert (await one(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team_id, u=user.id)).role == "member"

  async def test_rejects_a_personal_team_invitation_token_as_invalid(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    await self.byra(session, kind="personal", name="Personal")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 400
    assert response.json()["error"] == "Inbjudan är ogiltig."

  async def test_returns_403_when_the_team_invite_email_does_not_match_the_user(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    await self.byra(session, email="annan@byra.se")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 403

  async def test_returns_410_and_marks_an_expired_team_invite(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    _, _, invite_id = await self.byra(session, expires_at=PAST)
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 410
    assert (await one(session, "SELECT status FROM team_invitations WHERE id = :i", i=invite_id)).status == "expired"

  async def test_returns_409_when_already_a_team_member_and_the_invitation_stays_spent(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    _, team_id, invite_id = await self.byra(session)
    await add_member(session, team_id, user.id, "member")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 409
    assert response.json()["error"] == "Du är redan medlem."
    # The membership exists, so the invitation is fulfilled: the claim is not given back.
    assert (await one(session, "SELECT status FROM team_invitations WHERE id = :i", i=invite_id)).status == "accepted"

  async def test_grants_only_the_companies_the_invitation_chose(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    admin, team_id, invite_id = await self.byra(session)
    first = await make_company(session, admin, active=False, team_id=team_id, name="Första AB")
    chosen_a = await make_company(session, admin, active=False, team_id=team_id, name="Vald A AB")
    chosen_b = await make_company(session, admin, active=False, team_id=team_id, name="Vald B AB")
    await session.execute(text("UPDATE team_invitations SET company_ids = :ids WHERE id = :i"), {"ids": [chosen_a, chosen_b], "i": invite_id})
    response = await client.post("/team/accept", json={"token": "abc"})
    assert response.status_code == 200
    member = await one(session, "SELECT all_companies FROM team_members WHERE team_id = :t AND user_id = :u", t=team_id, u=user.id)
    assert member.all_companies is False
    reached = {r.company_id for r in (await session.execute(text("SELECT company_id FROM company_members WHERE user_id = :u"), {"u": user.id})).all()}
    assert reached == {chosen_a, chosen_b}
    # The active company is picked among the chosen ones only.
    assert await active_company(session, user.id) in (chosen_a, chosen_b)
    assert first not in reached


class TestInviteInfo:
  async def test_returns_team_invite_info_with_company_name_doubling_as_the_team_name(self, app: FastAPI, session: AsyncSession) -> None:
    admin = await add_user(session, "admin@byra.se")
    team_id = await add_team(session, admin)
    await add_team_invite(session, team_id, admin)
    response = await anonymous(app, "GET", "/team/accept", headers={"X-Invite-Token": "abc"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["type"] == "team"
    assert data["teamName"] == "Siffran AB"
    assert data["companyName"] == "Siffran AB"
    assert data["expired"] is False
    assert data["alreadyHasAccount"] is True

  async def test_treats_a_personal_team_invitation_token_as_not_found(self, app: FastAPI, session: AsyncSession) -> None:
    admin = await add_user(session, "admin@byra.se")
    team_id = await add_team(session, admin, kind="personal", name="Personal")
    await add_team_invite(session, team_id, admin)
    response = await anonymous(app, "GET", "/team/accept", headers={"X-Invite-Token": "abc"})
    assert response.status_code == 404


class TestInviteInfoTokenHeader:
  """GET /team/accept takes the token from a header, never from the URL (CASA 2.1.1)."""

  async def test_refuses_a_token_sent_in_the_query_string_before_any_lookup(self, app: FastAPI, session: AsyncSession) -> None:
    admin = await add_user(session, "admin@byra.se")
    await add_team_invite(session, await add_team(session, admin), admin, token="gnubok_inv_abc")
    response = await anonymous(app, "GET", "/team/accept?token=gnubok_inv_abc")
    assert response.status_code == 400
    assert "skickas inte i adressen" in response.json()["error"]

  async def test_refuses_a_query_string_token_even_when_the_header_is_sent_too(self, app: FastAPI) -> None:
    response = await anonymous(app, "GET", "/team/accept?token=gnubok_inv_abc", headers={"X-Invite-Token": "gnubok_inv_abc"})
    assert response.status_code == 400

  async def test_answers_400_without_a_token(self, app: FastAPI) -> None:
    response = await anonymous(app, "GET", "/team/accept")
    assert response.status_code == 400
    assert response.json()["error"] == "Token saknas."

  async def test_marks_every_answer_no_store_since_the_url_no_longer_tells_invitations_apart(self, app: FastAPI) -> None:
    response = await anonymous(app, "GET", "/team/accept")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["vary"] == "X-Invite-Token"


class TestCompanyInviteInfo:
  async def test_names_the_profile_the_byra_prepared_for_the_client(self, app: FastAPI, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.companies.client_profile import PreparedProfile
    from api.teams import team_endpoints

    reads: list[tuple[Any, Any]] = []

    async def read_prepared_profile(_session: AsyncSession, company_id: Any, invited_by: Any) -> PreparedProfile:
      reads.append((company_id, invited_by))
      return PreparedProfile(id="sole-trader", name="Sole trader", name_sv="Enskild firma")  # type: ignore[arg-type]

    monkeypatch.setattr(team_endpoints, "read_prepared_profile", read_prepared_profile)
    byra_user = await add_user(session, "byra@byra.se")
    company_id = await make_company(session, byra_user, active=False, name="Klient AB")
    await add_company_invite(session, company_id, byra_user, email="kund@test.se")
    response = await anonymous(app, "GET", "/team/accept", headers={"X-Invite-Token": "abc"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["type"], data["companyName"]) == ("company", "Klient AB")
    assert data["preparedProfile"] == {"id": "sole-trader", "name": "Sole trader", "name_sv": "Enskild firma"}
    assert reads == [(company_id, byra_user)]

  async def test_answers_null_when_nothing_was_prepared_and_the_invite_still_loads(self, app: FastAPI, session: AsyncSession) -> None:
    owner = await add_user(session, "owner@acme.se")
    company_id = await make_company(session, owner, active=False, name="Klient AB")
    await add_company_invite(session, company_id, owner, email="kund@test.se")
    response = await anonymous(app, "GET", "/team/accept", headers={"X-Invite-Token": "abc"})
    assert response.status_code == 200
    assert response.json()["data"]["preparedProfile"] is None
    assert response.json()["data"]["companyName"] == "Klient AB"


def expect_nothing_leaked(body: Any) -> None:
  """A stranger's answer names nobody and nothing that is being joined."""
  import json

  dumped = json.dumps(body, ensure_ascii=False)
  for leak in ("example.com", "acme.se", "byra.se", "Klient AB", "Siffran AB"):
    assert leak not in dumped, leak


class TestSettledInviteInfo:
  """For #206: one sentence ("redan använts") used to answer every invitation that was no longer pending, and it sent
  the person who had already joined off to ask for a new one."""

  async def company_invite(self, session: AsyncSession, status: str) -> UUID:
    owner = await add_user(session, "owner@acme.se")
    company_id = await make_company(session, owner, active=False, name="Klient AB")
    await add_company_invite(session, company_id, owner, email="Test@example.com", status=status)
    return company_id

  async def get(self, client: httpx.AsyncClient) -> httpx.Response:
    return await client.get("/team/accept", headers={"X-Invite-Token": "abc"})

  async def test_says_a_revoked_invitation_was_withdrawn_without_asking_who_is_calling(self, app: FastAPI, session: AsyncSession) -> None:
    await self.company_invite(session, "revoked")
    response = await anonymous(app, "GET", "/team/accept", headers={"X-Invite-Token": "abc"})
    assert response.status_code == 410
    assert response.json()["reason"] == "revoked"
    assert "dragits tillbaka" in response.json()["error"]
    expect_nothing_leaked(response.json())

  async def test_says_an_invitation_marked_expired_has_expired(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    await self.company_invite(session, "expired")
    response = await self.get(client)
    assert response.status_code == 410
    assert response.json()["reason"] == "expired"
    assert "gått ut" in response.json()["error"]
    expect_nothing_leaked(response.json())

  async def test_tells_a_caller_who_is_not_signed_in_only_that_it_was_used_and_that_they_can_log_in(self, app: FastAPI, session: AsyncSession) -> None:
    await self.company_invite(session, "accepted")
    response = await anonymous(app, "GET", "/team/accept", headers={"X-Invite-Token": "abc"})
    assert response.status_code == 410
    assert response.json()["reason"] == "used"
    assert "logga in" in response.json()["error"]
    expect_nothing_leaked(response.json())

  async def test_answers_200_already_member_for_the_signed_in_person_who_joined_through_it(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    company_id = await self.company_invite(session, "accepted")
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": company_id, "u": user.id})
    response = await self.get(client)
    assert response.status_code == 200
    assert response.json()["data"] == {"type": "company", "alreadyMember": True, "companyName": "Klient AB"}

  async def test_tells_a_signed_in_caller_with_another_address_that_this_account_has_not_joined(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    owner = await add_user(session, "owner@acme.se")
    company_id = await make_company(session, owner, active=False, name="Klient AB")
    await add_company_invite(session, company_id, owner, email="stranger@acme.se", status="accepted")
    response = await self.get(client)
    assert response.status_code == 410
    assert response.json()["reason"] == "used_other_account"
    expect_nothing_leaked(response.json())

  async def test_does_not_call_the_invitee_a_member_once_the_membership_is_gone(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    await self.company_invite(session, "accepted")
    response = await self.get(client)
    assert response.status_code == 410
    assert response.json()["reason"] == "used_other_account"
    expect_nothing_leaked(response.json())

  async def test_tells_the_same_cases_apart_for_a_byra_team_invitation(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    admin = await add_user(session, "admin@byra.se")
    team_id = await add_team(session, admin)
    invite_id = await add_team_invite(session, team_id, admin, email="test@example.com", status="revoked")
    revoked = await self.get(client)
    assert (revoked.status_code, revoked.json()["reason"]) == (410, "revoked")
    expect_nothing_leaked(revoked.json())

    await session.execute(text("UPDATE team_invitations SET status = 'accepted' WHERE id = :i"), {"i": invite_id})
    await add_member(session, team_id, user.id, "member")
    joined = await self.get(client)
    assert joined.status_code == 200
    assert joined.json()["data"] == {"type": "team", "alreadyMember": True, "companyName": "Siffran AB"}


# ── POST /team/invite ────────────────────────────────────────────────────────────────────────────────────────


async def byra_with_caller(session: AsyncSession, user: User, role: str = "admin") -> UUID:
  await add_profile(session, user.id, "admin@byra.se")
  team_id = await add_team(session, user.id, name="Siffran AB", created_at=datetime(2026, 1, 1, tzinfo=UTC))
  await add_member(session, team_id, user.id, role)
  return team_id


async def personal_team(session: AsyncSession, user: User) -> UUID:
  team_id = await add_team(session, user.id, kind="personal", name="Personal", created_at=datetime(2026, 1, 2, tzinfo=UTC))
  await add_member(session, team_id, user.id, "owner")
  return team_id


class TestTeamInvite:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/team/invite", json={"email": "konsult@byra.se"})).status_code == 401

  async def test_returns_400_on_an_invalid_email(self, client: httpx.AsyncClient) -> None:
    assert (await client.post("/team/invite", json={"email": "not-an-email"})).status_code == 400

  async def test_returns_403_with_the_legacy_message_for_a_personal_team_only_user(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await personal_team(session, user)
    response = await client.post("/team/invite", json={"email": "konsult@byra.se"})
    assert response.status_code == 403
    assert response.json()["error"] == "Teaminbjudningar är inaktiverade. Bjud in via enskilda företag."

  async def test_returns_403_with_the_legacy_message_when_explicitly_targeting_the_personal_team(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await byra_with_caller(session, user)
    personal = await personal_team(session, user)
    response = await client.post("/team/invite", json={"email": "konsult@byra.se", "teamId": str(personal)})
    assert response.status_code == 403
    assert response.json()["error"] == "Teaminbjudningar är inaktiverade. Bjud in via enskilda företag."

  async def test_returns_404_for_a_team_id_outside_the_caller_memberships(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_with_caller(session, user)
    response = await client.post("/team/invite", json={"email": "konsult@byra.se", "teamId": "cccccccc-cccc-4ccc-8ccc-cccccccccccc"})
    assert response.status_code == 404

  async def test_returns_403_when_the_caller_is_a_plain_team_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_with_caller(session, user, role="member")
    response = await client.post("/team/invite", json={"email": "konsult@byra.se"})
    assert response.status_code == 403
    assert response.json()["error"] == "Behörighet saknas."

  async def test_creates_an_invitation_and_returns_the_accept_link_for_a_byra_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, fakes: Fakes
  ) -> None:
    team_id = await byra_with_caller(session, user)
    await personal_team(session, user)
    response = await client.post("/team/invite", json={"email": " Konsult@Byra.se "})
    assert response.status_code == 200
    data = response.json()["data"]
    row = await one(
      session, "SELECT id, role, token_hash, invited_by, status, expires_at FROM team_invitations WHERE team_id = :t AND email = 'konsult@byra.se'", t=team_id
    )
    assert data["id"] == str(row.id)
    assert data["teamId"] == str(team_id)
    assert data["email"] == "konsult@byra.se"
    assert data["role"] == "member"
    assert data["status"] == "pending"
    assert data["expires_at"] == "2099-01-08T00:00:00.000Z"
    assert data["email_sent"] is True
    assert data["inviteUrl"] == "https://app.gnubok.se/invite/gnubok_inv_test-token"
    assert len(fakes.sent) == 1
    mail = fakes.sent[0]
    assert mail.to == "konsult@byra.se"
    assert mail.from_name is None
    assert mail.from_address is None
    assert "https://app.gnubok.se/invite/gnubok_inv_test-token" in mail.html
    assert (row.role, row.token_hash, row.invited_by, row.status, row.expires_at) == ("member", "hash-test-token", user.id, "pending", FUTURE)

  async def test_stores_the_chosen_companies_on_a_member_invitation(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_with_caller(session, user, role="owner")
    company_a = await make_company(session, user, active=False, team_id=team_id, name="Klient A AB")
    company_b = await make_company(session, user, active=False, team_id=team_id, name="Klient B AB")
    response = await client.post(
      "/team/invite", json={"email": "konsult@byra.se", "role": "member", "companyIds": [str(company_a), str(company_b), str(company_a)]}
    )
    assert response.status_code == 200
    # Duplicates are dropped by the schema.
    assert response.json()["data"]["company_ids"] == [str(company_a), str(company_b)]
    row = await one(session, "SELECT company_ids FROM team_invitations WHERE team_id = :t AND email = 'konsult@byra.se'", t=team_id)
    assert row.company_ids == [company_a, company_b]

  async def test_stores_null_every_company_when_no_companies_are_chosen(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_with_caller(session, user, role="owner")
    assert (await client.post("/team/invite", json={"email": "konsult@byra.se"})).status_code == 200
    assert (await one(session, "SELECT company_ids FROM team_invitations WHERE team_id = :t", t=team_id)).company_ids is None

  async def test_returns_400_when_a_chosen_company_is_not_a_client_of_the_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_with_caller(session, user, role="owner")
    company_a = await make_company(session, user, active=False, team_id=team_id, name="Klient A AB")
    elsewhere = await make_company(session, user, active=False, name="Annan AB")
    response = await client.post("/team/invite", json={"email": "konsult@byra.se", "companyIds": [str(company_a), str(elsewhere)]})
    assert response.status_code == 400
    assert response.json()["error"] == "Ett eller flera bolag hör inte till byrån."
    assert await one(session, "SELECT 1 FROM team_invitations WHERE team_id = :t", t=team_id) is None

  async def test_returns_400_for_chosen_companies_on_an_admin_invitation(self, client: httpx.AsyncClient) -> None:
    response = await client.post("/team/invite", json={"email": "konsult@byra.se", "role": "admin", "companyIds": ["dddddddd-dddd-4ddd-8ddd-dddddddddddd"]})
    assert response.status_code == 400

  async def test_returns_400_for_an_empty_company_choice(self, client: httpx.AsyncClient) -> None:
    assert (await client.post("/team/invite", json={"email": "konsult@byra.se", "companyIds": []})).status_code == 400

  async def test_sends_the_invite_mail_in_the_byra_brand(self, client: httpx.AsyncClient, session: AsyncSession, user: User, fakes: Fakes) -> None:
    team_id = await byra_with_caller(session, user)
    fakes.brand = make_brand(team_id=str(team_id))
    response = await client.post("/team/invite", json={"email": "konsult@byra.se"})
    assert response.status_code == 200
    assert [str(t) for t in fakes.brand_calls] == [str(team_id)]
    data = response.json()["data"]
    assert data["email_sent"] is True
    assert data["inviteUrl"] == "https://app.siffra.se/invite/gnubok_inv_test-token"
    mail = fakes.sent[0]
    assert mail.from_name == "Siffra"
    assert mail.from_address == "noreply@post.siffra.se"
    assert mail.reply_to == "support@siffra.se"
    assert "Siffra" in mail.subject
    assert "https://app.siffra.se/invite/gnubok_inv_test-token" in mail.html
    assert "accounted" not in mail.html.lower()

  async def test_keeps_the_invitation_valid_when_the_mail_send_fails(self, client: httpx.AsyncClient, session: AsyncSession, user: User, fakes: Fakes) -> None:
    team_id = await byra_with_caller(session, user)
    fakes.result = SendEmailResult(success=False, error="boom")
    response = await client.post("/team/invite", json={"email": "konsult@byra.se"})
    assert response.status_code == 200
    data = response.json()["data"]
    row = await one(session, "SELECT id FROM team_invitations WHERE team_id = :t", t=team_id)
    assert data["id"] == str(row.id)
    assert data["email_sent"] is False
    assert "/invite/gnubok_inv_test-token" in data["inviteUrl"]

  async def test_skips_the_mail_when_the_email_service_is_not_configured(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, fakes: Fakes
  ) -> None:
    await byra_with_caller(session, user)
    fakes.configured = False
    response = await client.post("/team/invite", json={"email": "konsult@byra.se"})
    assert response.status_code == 200
    assert response.json()["data"]["email_sent"] is False
    assert fakes.sent == []

  async def test_returns_409_when_the_invitee_is_already_a_team_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_with_caller(session, user)
    konsult = await add_user(session, "konsult@byra.se")
    await add_member(session, team_id, konsult, "member")
    response = await client.post("/team/invite", json={"email": "konsult@byra.se"})
    assert response.status_code == 409
    assert response.json()["error"] == "Denna person är redan medlem."

  async def test_returns_409_when_a_live_pending_invitation_already_exists(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_with_caller(session, user)
    await add_team_invite(session, team_id, user.id)
    response = await client.post("/team/invite", json={"email": "konsult@byra.se"})
    assert response.status_code == 409

  async def test_re_issues_a_revoked_invitation_in_place(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_with_caller(session, user)
    invite_id = await add_team_invite(session, team_id, user.id, status="revoked")
    response = await client.post("/team/invite", json={"email": "konsult@byra.se", "role": "admin"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == str(invite_id)
    assert data["role"] == "admin"
    row = await one(session, "SELECT status, token_hash, role FROM team_invitations WHERE id = :i", i=invite_id)
    assert (row.status, row.token_hash, row.role) == ("pending", "hash-test-token", "admin")
    assert (await one(session, "SELECT count(*) AS n FROM team_invitations WHERE team_id = :t", t=team_id)).n == 1


# ── /team/invite/{id} ────────────────────────────────────────────────────────────────────────────────────────


async def managed_invite(session: AsyncSession, user: User, *, caller_role: str = "admin", kind: str = "byra", status: str = "pending") -> tuple[UUID, UUID]:
  team_id = await add_team(session, user.id, kind=kind)
  await add_member(session, team_id, user.id, caller_role)
  invite_id = await add_team_invite(session, team_id, user.id, role="admin", status=status)
  return team_id, invite_id


class TestRevokeTeamInvite:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"/team/invite/{uuid4()}")).status_code == 401

  async def test_returns_404_when_the_invitation_does_not_exist(self, client: httpx.AsyncClient) -> None:
    assert (await client.delete(f"/team/invite/{uuid4()}")).status_code == 404

  async def test_returns_403_with_the_legacy_message_for_a_personal_team_invitation(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, invite_id = await managed_invite(session, user, kind="personal", caller_role="owner")
    response = await client.delete(f"/team/invite/{invite_id}")
    assert response.status_code == 403
    assert response.json()["error"] == "Teaminbjudningar är inaktiverade."

  async def test_returns_403_when_the_caller_is_a_plain_team_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, invite_id = await managed_invite(session, user, caller_role="member")
    response = await client.delete(f"/team/invite/{invite_id}")
    assert response.status_code == 403
    assert response.json()["error"] == "Behörighet saknas."

  async def test_returns_409_when_the_invitation_was_already_used(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, invite_id = await managed_invite(session, user, status="accepted")
    assert (await client.delete(f"/team/invite/{invite_id}")).status_code == 409

  async def test_revokes_a_pending_invitation_for_a_byra_admin(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, invite_id = await managed_invite(session, user)
    response = await client.delete(f"/team/invite/{invite_id}")
    assert response.status_code == 200
    assert response.json()["data"] == {"id": str(invite_id), "status": "revoked"}
    assert (await one(session, "SELECT status FROM team_invitations WHERE id = :i", i=invite_id)).status == "revoked"

  async def test_answers_404_for_an_id_that_is_not_a_uuid(self, client: httpx.AsyncClient) -> None:
    assert (await client.delete("/team/invite/invite-1")).status_code == 404


class TestResendTeamInvite:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"/team/invite/{uuid4()}")).status_code == 401

  async def test_returns_404_when_the_invitation_does_not_exist(self, client: httpx.AsyncClient) -> None:
    assert (await client.post(f"/team/invite/{uuid4()}")).status_code == 404

  async def test_returns_403_with_the_legacy_message_for_a_personal_team_invitation(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, invite_id = await managed_invite(session, user, kind="personal", caller_role="owner")
    response = await client.post(f"/team/invite/{invite_id}")
    assert response.status_code == 403
    assert response.json()["error"] == "Teaminbjudningar är inaktiverade."

  async def test_returns_403_when_the_caller_is_a_plain_team_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User, fakes: Fakes) -> None:
    _, invite_id = await managed_invite(session, user, caller_role="member")
    response = await client.post(f"/team/invite/{invite_id}")
    assert response.status_code == 403
    assert response.json()["error"] == "Behörighet saknas."
    assert fakes.sent == []

  async def test_returns_409_when_the_invitation_was_already_used(self, client: httpx.AsyncClient, session: AsyncSession, user: User, fakes: Fakes) -> None:
    _, invite_id = await managed_invite(session, user, status="accepted")
    assert (await client.post(f"/team/invite/{invite_id}")).status_code == 409
    assert fakes.sent == []

  async def test_re_issues_the_token_and_re_sends_the_mail_for_a_byra_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, fakes: Fakes
  ) -> None:
    team_id, invite_id = await managed_invite(session, user)
    response = await client.post(f"/team/invite/{invite_id}")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == str(invite_id)
    assert data["teamId"] == str(team_id)
    assert data["email"] == "konsult@byra.se"
    assert data["role"] == "admin"
    assert data["status"] == "pending"
    assert data["email_sent"] is True
    assert data["inviteUrl"] == "https://app.gnubok.se/invite/gnubok_inv_test-token"
    row = await one(session, "SELECT token_hash, invited_by, expires_at FROM team_invitations WHERE id = :i", i=invite_id)
    assert (row.token_hash, row.invited_by, row.expires_at) == ("hash-test-token", user.id, FUTURE)
    assert [str(t) for t in fakes.brand_calls] == [str(team_id)]
    assert fakes.sent[0].to == "konsult@byra.se"

  async def test_keeps_the_invitation_valid_and_returns_the_link_when_the_mail_send_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, fakes: Fakes
  ) -> None:
    _, invite_id = await managed_invite(session, user)
    fakes.result = SendEmailResult(success=False, error="boom")
    response = await client.post(f"/team/invite/{invite_id}")
    assert response.status_code == 200
    assert response.json()["data"]["email_sent"] is False
    assert "/invite/gnubok_inv_test-token" in response.json()["data"]["inviteUrl"]


# ── GET /team/members ────────────────────────────────────────────────────────────────────────────────────────


class TestTeamMembers:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/team/members")).status_code == 401

  async def test_returns_the_empty_shape_for_a_teamless_user(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    response = await client.get("/team/members")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["hasTeam"] is False
    assert data["members"] == []
    assert data["teamId"] is None
    assert data["ownsCompany"] is True

  async def test_defaults_to_the_byra_team_when_the_user_is_in_both(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    personal = await personal_team(session, user)
    owner = await add_user(session, "owner@byra.se")
    byra = await add_team(session, owner, created_at=datetime(2026, 1, 1, tzinfo=UTC))
    await add_member(session, byra, owner, "owner", joined_at=datetime(2026, 1, 1, tzinfo=UTC))
    await add_member(session, byra, user.id, "admin", joined_at=datetime(2026, 2, 1, tzinfo=UTC))
    await add_profile(session, user.id, "test@example.com")
    response = await client.get("/team/members")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["teamId"] == str(byra)
    assert data["teamKind"] == "byra"
    assert data["teamName"] == "Siffran AB"
    assert data["canInvite"] is True
    assert data["isOwner"] is False
    assert len(data["members"]) == 2
    assert data["members"][1]["user_id"] == str(user.id)
    assert data["members"][1]["email"] == "test@example.com"
    assert data["members"][1]["is_current_user"] is True
    assert sorted(t["id"] for t in data["teams"]) == sorted([str(byra), str(personal)])

  async def test_returns_pending_invitations_for_a_byra_admin(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_with_caller(session, user)
    invite_id = await add_team_invite(session, team_id, user.id, email="ny@byra.se")
    await add_team_invite(session, team_id, user.id, email="gammal@byra.se", status="revoked", token="old")
    data = (await client.get("/team/members")).json()["data"]
    assert data["canInvite"] is True
    assert len(data["invitations"]) == 1
    assert data["invitations"][0]["id"] == str(invite_id)
    assert data["invitations"][0]["email"] == "ny@byra.se"

  async def test_a_byra_plain_member_gets_no_invitation_list(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_with_caller(session, user, role="member")
    await add_team_invite(session, team_id, user.id, email="ny@byra.se")
    assert (await client.get("/team/members")).json()["data"]["invitations"] == []

  async def test_a_byra_plain_member_cannot_invite(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_with_caller(session, user, role="member")
    assert (await client.get("/team/members")).json()["data"]["canInvite"] is False

  async def test_team_id_targets_the_personal_team_explicitly(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_with_caller(session, user)
    personal = await personal_team(session, user)
    response = await client.get(f"/team/members?teamId={personal}")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["teamId"] == str(personal)
    assert data["teamKind"] == "personal"
    assert data["isOwner"] is True
    assert data["canInvite"] is False

  async def test_returns_404_for_a_team_id_outside_the_caller_memberships(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_with_caller(session, user)
    assert (await client.get(f"/team/members?teamId={uuid4()}")).status_code == 404

  async def test_lists_the_team_companies_and_which_ones_each_limited_member_reaches(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    team_id = await byra_with_caller(session, user, role="owner")
    konsult = await add_user(session, "konsult@byra.se")
    await add_member(session, team_id, konsult, "member", joined_at=datetime(2026, 2, 2, tzinfo=UTC))
    company_a = await team_client(session, team_id, "Alfa AB")
    company_b = await team_client(session, team_id, "Beta AB")
    company_c = await team_client(session, team_id, "Gamma AB")
    elsewhere = await make_company(session, user, active=False, name="Annan AB")
    await session.execute(text("UPDATE team_members SET all_companies = false WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": konsult})
    await session.execute(text("DELETE FROM company_members WHERE user_id = :u"), {"u": konsult})
    await session.execute(
      text("""
        INSERT INTO company_members (company_id, user_id, role, source)
        VALUES (:a, :u, 'member', 'team'), (:b, :u, 'member', 'direct'), (:e, :u, 'member', 'direct')
      """),
      {"a": company_a, "b": company_b, "e": elsewhere, "u": konsult},
    )
    invite_id = await add_team_invite(session, team_id, user.id, email="ny@byra.se")
    await session.execute(text("UPDATE team_invitations SET company_ids = ARRAY[CAST(:a AS uuid)] WHERE id = :i"), {"a": company_a, "i": invite_id})

    data = (await client.get("/team/members")).json()["data"]

    assert [c["id"] for c in data["companies"]] == [str(company_a), str(company_b), str(company_c)]
    me = next(m for m in data["members"] if m["user_id"] == str(user.id))
    assert (me["all_companies"], me["company_ids"], me["direct_company_ids"]) == (True, [], [])
    limited = next(m for m in data["members"] if m["user_id"] == str(konsult))
    assert (limited["all_companies"], limited["company_ids"], limited["direct_company_ids"]) == (False, [str(company_a)], [str(company_b)])
    assert data["invitations"][0]["company_ids"] == [str(company_a)]


# ── /team/members/{id}───────────────────────────────────────────────────────────────────────────────────────


async def roster(
  session: AsyncSession, user: User, *, caller_role: str = "admin", target_role: str = "member", kind: str = "byra", owners: int = 1
) -> tuple[UUID, UUID]:
  """A team with the caller in caller_role, a target member in target_role, and extra owners up to `owners`; the
  caller has a company of their own (with_route_context needs an active company)."""
  await make_company(session, user, name="Byråns AB")
  team_id = await add_team(session, user.id, kind=kind)
  await add_member(session, team_id, user.id, caller_role)
  target = await add_member(session, team_id, await add_user(session, "konsult@byra.se"), target_role)
  present = (1 if caller_role == "owner" else 0) + (1 if target_role == "owner" else 0)
  for i in range(owners - present):
    await add_member(session, team_id, await add_user(session, f"owner{i}@byra.se"), "owner")
  return team_id, target


async def target_role(session: AsyncSession, member_id: UUID) -> str | None:
  row = await one(session, "SELECT role FROM team_members WHERE id = :i", i=member_id)
  return row.role if row is not None else None


class TestUpdateTeamMemberRole:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", f"/team/members/{uuid4()}", json={"role": "admin"})).status_code == 401

  async def test_returns_400_for_an_invalid_role(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    assert (await client.patch(f"/team/members/{uuid4()}", json={"role": "viewer"})).status_code == 400

  async def test_returns_404_when_the_membership_row_does_not_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    assert (await client.patch(f"/team/members/{uuid4()}", json={"role": "admin"})).status_code == 404

  async def test_returns_403_with_the_legacy_message_for_a_personal_team_membership(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="owner", kind="personal")
    response = await client.patch(f"/team/members/{target}", json={"role": "admin"})
    assert response.status_code == 403
    assert response.json()["error"] == "Team har bara en ägare och kan inte ändras."

  async def test_returns_403_when_the_caller_is_a_plain_team_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="member")
    response = await client.patch(f"/team/members/{target}", json={"role": "admin"})
    assert response.status_code == 403
    assert response.json()["error"] == "Behörighet saknas."

  async def test_only_an_owner_may_grant_the_owner_role(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="admin")
    assert (await client.patch(f"/team/members/{target}", json={"role": "owner"})).status_code == 403
    assert await target_role(session, target) == "member"

  async def test_only_an_owner_may_change_an_owners_role(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="admin", target_role="owner", owners=2)
    assert (await client.patch(f"/team/members/{target}", json={"role": "member"})).status_code == 403
    assert await target_role(session, target) == "owner"

  async def test_returns_409_when_demoting_the_last_owner(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, me = await roster(session, user, caller_role="owner", target_role="member")
    caller_row = (await one(session, "SELECT id FROM team_members WHERE user_id = :u AND role = 'owner'", u=user.id)).id
    response = await client.patch(f"/team/members/{caller_row}", json={"role": "admin"})
    assert response.status_code == 409
    assert response.json()["error"] == "Teamet måste ha minst en ägare."
    assert await target_role(session, caller_row) == "owner"

  async def test_demotes_a_non_last_owner_when_the_caller_is_an_owner(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="owner", target_role="owner", owners=2)
    response = await client.patch(f"/team/members/{target}", json={"role": "admin"})
    assert response.status_code == 200
    assert response.json()["data"]["id"] == str(target)
    assert response.json()["data"]["role"] == "admin"
    assert await target_role(session, target) == "admin"

  async def test_promotes_a_member_to_admin_for_a_byra_admin_caller(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id, target = await roster(session, user, caller_role="admin")
    target_user = (await one(session, "SELECT user_id FROM team_members WHERE id = :i", i=target)).user_id
    response = await client.patch(f"/team/members/{target}", json={"role": "admin"})
    assert response.status_code == 200
    assert response.json()["data"] == {"id": str(target), "user_id": str(target_user), "team_id": str(team_id), "role": "admin"}
    assert await target_role(session, target) == "admin"

  async def test_is_a_no_op_when_the_role_is_unchanged(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="admin", target_role="admin")
    before = (await one(session, "SELECT xmin::text AS x FROM team_members WHERE id = :i", i=target)).x
    response = await client.patch(f"/team/members/{target}", json={"role": "admin"})
    assert response.status_code == 200
    assert response.json()["data"]["role"] == "admin"
    assert (await one(session, "SELECT xmin::text AS x FROM team_members WHERE id = :i", i=target)).x == before


async def team_client(session: AsyncSession, team_id: UUID, name: str) -> UUID:
  owner = (await one(session, "SELECT created_by FROM teams WHERE id = :t", t=team_id)).created_by
  return await make_company(session, owner, active=False, team_id=team_id, name=name)


async def reached_companies(session: AsyncSession, member_id: UUID) -> set[UUID]:
  user_id = (await one(session, "SELECT user_id FROM team_members WHERE id = :i", i=member_id)).user_id
  rows = (await session.execute(text("SELECT company_id FROM company_members WHERE user_id = :u AND source = 'team'"), {"u": user_id})).all()
  return {r.company_id for r in rows}


class TestUpdateTeamMemberCompanies:
  """PATCH /team/members/{id} with companyIds: which client companies a member reaches."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", f"/team/members/{uuid4()}", json={"companyIds": [str(uuid4())]})).status_code == 401

  async def test_returns_400_for_an_empty_choice_or_a_non_uuid_id(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user)
    assert (await client.patch(f"/team/members/{target}", json={"companyIds": []})).status_code == 400
    assert (await client.patch(f"/team/members/{target}", json={"companyIds": ["not-a-uuid"]})).status_code == 400

  async def test_returns_404_when_the_membership_row_does_not_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    assert (await client.patch(f"/team/members/{uuid4()}", json={"companyIds": [str(uuid4())]})).status_code == 404

  async def test_returns_403_when_the_caller_is_a_plain_team_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id, target = await roster(session, user, caller_role="member")
    company = await team_client(session, team_id, "Klient A AB")
    assert (await client.patch(f"/team/members/{target}", json={"companyIds": [str(company)]})).status_code == 403
    assert (await one(session, "SELECT all_companies FROM team_members WHERE id = :i", i=target)).all_companies is True

  async def test_returns_400_when_the_target_is_an_admin_managers_have_every_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    team_id, target = await roster(session, user, caller_role="owner", target_role="admin")
    company = await team_client(session, team_id, "Klient A AB")
    response = await client.patch(f"/team/members/{target}", json={"companyIds": [str(company)]})
    assert response.status_code == 400
    assert response.json()["error"] == "Ägare och administratörer når alltid alla bolag."

  async def test_returns_400_when_a_chosen_company_is_not_a_client_of_the_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id, target = await roster(session, user)
    company = await team_client(session, team_id, "Klient A AB")
    elsewhere = await make_company(session, user, active=False, name="Annan AB")
    response = await client.patch(f"/team/members/{target}", json={"companyIds": [str(company), str(elsewhere)]})
    assert response.status_code == 400
    assert response.json()["error"] == "Ett eller flera bolag hör inte till byrån."
    assert (await one(session, "SELECT all_companies FROM team_members WHERE id = :i", i=target)).all_companies is True

  async def test_limits_a_member_to_the_chosen_companies(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id, target = await roster(session, user)
    company_a = await team_client(session, team_id, "Klient A AB")
    company_b = await team_client(session, team_id, "Klient B AB")
    other = await team_client(session, team_id, "Klient C AB")
    response = await client.patch(f"/team/members/{target}", json={"companyIds": [str(company_a), str(company_b)]})
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["all_companies"], data["company_ids"]) == (False, [str(company_a), str(company_b)])
    assert await reached_companies(session, target) == {company_a, company_b}
    assert other not in await reached_companies(session, target)

  async def test_null_gives_the_member_every_company_again_for_an_admin_target_too(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id, target = await roster(session, user, caller_role="owner", target_role="admin")
    response = await client.patch(f"/team/members/{target}", json={"companyIds": None})
    assert response.status_code == 200
    assert response.json()["data"]["all_companies"] is True
    assert (await one(session, "SELECT all_companies FROM team_members WHERE id = :i", i=target)).all_companies is True

  async def test_returns_500_when_the_write_fails(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    team_id, target = await roster(session, user)
    company = await team_client(session, team_id, "Klient A AB")
    with monkeypatch.context() as patch:
      fail_sql(patch, "UPDATE team_members SET all_companies = false")
      response = await client.patch(f"/team/members/{target}", json={"companyIds": [str(company)]})
    assert response.status_code == 500
    assert response.json()["error"] == "Kunde inte ändra tillgången."


class TestRemoveTeamMember:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"/team/members/{uuid4()}")).status_code == 401

  async def test_returns_404_when_the_membership_row_does_not_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    assert (await client.delete(f"/team/members/{uuid4()}")).status_code == 404

  async def test_returns_403_with_the_legacy_message_for_a_personal_team_membership(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="owner", kind="personal")
    response = await client.delete(f"/team/members/{target}")
    assert response.status_code == 403
    assert response.json()["error"] == "Team har bara en ägare och kan inte ändras."

  async def test_returns_403_when_the_caller_is_a_plain_team_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="member")
    assert (await client.delete(f"/team/members/{target}")).status_code == 403
    assert await target_role(session, target) == "member"

  async def test_only_an_owner_may_remove_an_owner(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    _, target = await roster(session, user, caller_role="admin", target_role="owner", owners=2)
    assert (await client.delete(f"/team/members/{target}")).status_code == 403
    assert await target_role(session, target) == "owner"

  async def test_returns_409_when_removing_the_last_owner(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await roster(session, user, caller_role="owner")
    caller_row = (await one(session, "SELECT id FROM team_members WHERE user_id = :u AND role = 'owner'", u=user.id)).id
    response = await client.delete(f"/team/members/{caller_row}")
    assert response.status_code == 409
    assert response.json()["error"] == "Teamet måste ha minst en ägare."
    assert await target_role(session, caller_row) == "owner"

  async def test_removes_a_member_for_a_byra_admin_company_cleanup_is_the_trigger(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id, target = await roster(session, user, caller_role="admin")
    target_user = (await one(session, "SELECT user_id FROM team_members WHERE id = :i", i=target)).user_id
    client_company = await make_company(session, user, name="Klient AB", active=False, team_id=team_id)
    await session.execute(
      text("INSERT INTO company_members (company_id, user_id, role, source) VALUES (:c, :u, 'member', 'team') ON CONFLICT DO NOTHING"),
      {"c": client_company, "u": target_user},
    )
    response = await client.delete(f"/team/members/{target}")
    assert response.status_code == 200
    assert response.json()["data"] == {"id": str(target), "removed": True}
    assert await target_role(session, target) is None
    # The BEFORE DELETE sync trigger removed the team-sourced company membership.
    assert await one(session, "SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u", c=client_company, u=target_user) is None


# ── Failure branches: the TS got a supabase error back (never a throw) and ignored it ────────────────────────────


def fail_sql(monkeypatch: pytest.MonkeyPatch, fragment: str) -> list[str]:
  """Make every statement whose SQL contains `fragment` fail as a database error would; returns the failed SQL."""
  from sqlalchemy.exc import OperationalError

  failed: list[str] = []
  original = AsyncSession.execute

  async def execute(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
    sql = str(statement)
    if fragment in sql:
      failed.append(sql)
      raise OperationalError(sql, {}, Exception("injected failure"))
    return await original(self, statement, *args, **kwargs)

  monkeypatch.setattr(AsyncSession, "execute", execute)
  return failed


class TestIgnoredDatabaseErrors:
  async def test_an_expired_company_invite_answers_410_when_marking_it_expired_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    owner = await add_user(session, "owner@acme.se")
    company_id = await make_company(session, owner, active=False)
    await add_company_invite(session, company_id, owner, expires_at=PAST)
    failed = fail_sql(monkeypatch, "UPDATE company_invitations SET status = 'expired'")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert failed
    assert response.status_code == 410
    assert response.json()["error"] == "Inbjudan har gått ut."

  async def test_a_company_invite_creates_nothing_when_the_claim_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # At the pin the claim is the first write: a failed claim answers 500 and nobody joins (it used to be ignored).
    owner = await add_user(session, "owner@acme.se")
    company_id = await make_company(session, owner, active=False)
    invite_id = await add_company_invite(session, company_id, owner, email="test@example.com")
    with monkeypatch.context() as patch:
      failed = fail_sql(patch, "UPDATE company_invitations SET status = 'accepted'")
      response = await client.post("/team/accept", json={"token": "abc"})
    assert failed
    assert response.status_code == 500
    assert response.json()["error"] == "Kunde inte lägga till medlem."
    assert await one(session, "SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u", c=company_id, u=user.id) is None
    assert (await one(session, "SELECT status FROM company_invitations WHERE id = :i", i=invite_id)).status == "pending"

  async def test_team_members_answers_no_invitations_when_their_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    team_id = await byra_with_caller(session, user)
    await add_team_invite(session, team_id, user.id, email="ny@byra.se")
    failed = fail_sql(monkeypatch, "FROM team_invitations")
    response = await client.get("/team/members")
    assert failed
    assert response.status_code == 200
    assert response.json()["data"]["invitations"] == []
    assert response.json()["data"]["canInvite"] is True

  async def test_team_members_answers_empty_emails_when_the_profiles_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await byra_with_caller(session, user)
    failed = fail_sql(monkeypatch, "FROM profiles WHERE id IN")
    response = await client.get("/team/members")
    assert failed
    assert response.status_code == 200
    assert [m["email"] for m in response.json()["data"]["members"]] == [""]

  async def byra_invite(self, session: AsyncSession, **invite: Any) -> tuple[UUID, UUID, UUID]:
    admin = await add_user(session, "admin@byra.se")
    team_id = await add_team(session, admin)
    await add_member(session, team_id, admin, "owner")
    invite_id = await add_team_invite(session, team_id, admin, email="test@example.com", **invite)
    return admin, team_id, invite_id

  async def test_a_team_invite_reads_as_invalid_when_its_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self.byra_invite(session)
    failed = fail_sql(monkeypatch, "FROM team_invitations ti LEFT JOIN teams")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert failed
    assert response.status_code == 400
    assert response.json()["error"] == "Inbjudan är ogiltig."

  async def test_an_expired_team_invite_answers_410_when_marking_it_expired_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self.byra_invite(session, expires_at=PAST)
    failed = fail_sql(monkeypatch, "UPDATE team_invitations SET status = 'expired'")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert failed
    assert response.status_code == 410

  async def test_a_team_invite_is_accepted_when_the_preferences_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    admin, team_id, _ = await self.byra_invite(session)
    client_company = await make_company(session, admin, active=False, team_id=team_id)
    failed = fail_sql(monkeypatch, "SELECT active_company_id FROM user_preferences")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert failed
    assert response.status_code == 200
    assert response.json()["data"] == {"type": "team", "teamId": str(team_id), "teamName": "Siffran AB"}
    # No preferences read reads as no active company, so the team's first company is set, as in the TS.
    # (Read back under another spelling: the injected failure still matches the route's own query.)
    assert (await one(session, "SELECT active_company_id AS id FROM user_preferences WHERE user_id = :u", u=user.id)).id == client_company

  async def test_a_team_invite_is_accepted_when_the_first_company_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    admin, team_id, _ = await self.byra_invite(session)
    await make_company(session, admin, active=False, team_id=team_id)
    failed = fail_sql(monkeypatch, "FROM companies WHERE team_id = :t AND archived_at IS NULL")
    response = await client.post("/team/accept", json={"token": "abc"})
    assert failed
    assert response.status_code == 200
    assert await active_company(session, user.id) is None

  async def test_a_team_invite_creates_nothing_when_the_claim_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    _, team_id, invite_id = await self.byra_invite(session)
    with monkeypatch.context() as patch:
      failed = fail_sql(patch, "UPDATE team_invitations SET status = 'accepted'")
      response = await client.post("/team/accept", json={"token": "abc"})
    assert failed
    assert response.status_code == 500
    assert await one(session, "SELECT 1 FROM team_members WHERE team_id = :t AND user_id = :u", t=team_id, u=user.id) is None
    assert (await one(session, "SELECT status FROM team_invitations WHERE id = :i", i=invite_id)).status == "pending"

  # tenancy gate: the follow-up reads the TS also ran with their error ignored.

  async def test_an_invite_to_an_explicit_team_answers_404_when_the_memberships_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    team_id = await byra_with_caller(session, user)
    failed = fail_sql(monkeypatch, "FROM team_members tm LEFT JOIN teams t")
    response = await client.post("/team/invite", json={"email": "konsult@byra.se", "teamId": str(team_id)})
    assert failed
    assert response.status_code == 404
    assert response.json()["error"] == "Team hittades inte."

  async def test_an_invite_without_a_team_answers_the_legacy_403_when_the_memberships_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await byra_with_caller(session, user)
    failed = fail_sql(monkeypatch, "FROM team_members tm LEFT JOIN teams t")
    response = await client.post("/team/invite", json={"email": "konsult@byra.se"})
    assert failed
    assert response.status_code == 403
    assert response.json()["error"] == "Teaminbjudningar är inaktiverade. Bjud in via enskilda företag."

  async def test_team_members_answers_the_no_team_payload_when_the_memberships_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await byra_with_caller(session, user)
    await make_company(session, user)
    failed = fail_sql(monkeypatch, "FROM team_members tm LEFT JOIN teams t")
    response = await client.get("/team/members")
    assert failed
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["hasTeam"], data["teams"], data["teamId"], data["ownsCompany"]) == (False, [], None, True)

  async def test_team_members_answers_owns_company_false_when_the_owned_company_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user)
    failed = fail_sql(monkeypatch, "FROM company_members WHERE user_id = :u AND role = 'owner'")
    response = await client.get("/team/members")
    assert failed
    assert response.status_code == 200
    assert response.json()["data"]["hasTeam"] is False
    assert response.json()["data"]["ownsCompany"] is False

  async def test_demoting_an_owner_answers_409_when_the_owner_count_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    _, target = await roster(session, user, caller_role="owner", target_role="owner", owners=2)
    failed = fail_sql(monkeypatch, "FROM team_members WHERE team_id = :t AND role = 'owner'")
    response = await client.patch(f"/team/members/{target}", json={"role": "admin"})
    assert failed
    assert response.status_code == 409
    assert response.json()["error"] == "Teamet måste ha minst en ägare."
    assert await target_role(session, target) == "owner"

  async def test_removing_an_owner_answers_409_when_the_owner_count_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    _, target = await roster(session, user, caller_role="owner", target_role="owner", owners=2)
    failed = fail_sql(monkeypatch, "FROM team_members WHERE team_id = :t AND role = 'owner'")
    response = await client.delete(f"/team/members/{target}")
    assert failed
    assert response.status_code == 409
    assert response.json()["error"] == "Teamet måste ha minst en ägare."
    assert await target_role(session, target) == "owner"


class TestAcceptNullBody:
  async def test_a_json_null_body_is_an_unhandled_error_not_the_missing_token_400(self, app: FastAPI) -> None:
    # The TS read `body.token` on null, which threw: Next answered 500. Any other non-object body answers 400.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as raw:
      null_body = await raw.post("/team/accept", content=b"null", headers={"content-type": "application/json"})
      array_body = await raw.post("/team/accept", content=b"[]", headers={"content-type": "application/json"})
    assert null_body.status_code == 500
    assert array_body.status_code == 400
    assert array_body.json()["error"] == "Token saknas."
