"""Port of src/app/api/team/accept/__tests__/single-use.test.ts (17, new at the f55bc8614 pin; tenancy.delta.02).

An invitation is used once (CASA 1.3.2, "out of band verifier shall only be used once"). POST /team/accept used to
read the invitation, see `pending`, create the membership and only then write `accepted`; now one conditional UPDATE
claims the row (api.companies.pending_invites) and only the request that moved it creates a membership.

Accounted ran the route against stateful table mocks; here the tables are the migrated database. Two concurrent
requests share no session in a test, so the interleaving the TS built with held reads (both requests read `pending`
before either writes) is made by letting the other request win between this request's read and its claim: its
claim and membership run first, through the same redeem the route uses. A failing statement is one the database
refuses (fail_sql), as the TS's mocked errors were.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.companies import pending_invites
from api.models.user import User
from api.tests.platform.mail_fakes import accounted_branding  # noqa: F401 - the fixture
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.test_team_routes import PAST, add_company_invite, add_member, add_team, add_team_invite, add_user, anonymous, fail_sql, fakes, one  # noqa: F401 - fakes is the fixture
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_branding", "fakes")]

# The invitee is the test user (test@example.com).
INVITEE_EMAIL = "test@example.com"


def accept(client: httpx.AsyncClient) -> Any:
  return client.post("/team/accept", json={"token": "abc"})


async def status_of(session: AsyncSession, table: str, invite_id: UUID) -> str:
  return (await one(session, f"SELECT status FROM {table} WHERE id = :i", i=invite_id)).status


async def company_members(session: AsyncSession, company_id: UUID, user_id: UUID) -> int:
  return (
    await session.execute(text("SELECT count(*) FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
  ).scalar_one()


async def team_members(session: AsyncSession, team_id: UUID, user_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user_id})).scalar_one()


def between_read_and_claim(monkeypatch: pytest.MonkeyPatch, act: Any) -> None:
  """Run `act(session, table, invitation_id)` once, after this request read the invitation and before it claims it."""
  real_claim = pending_invites._claim_pending_invitation
  done: list[bool] = []

  async def claim(session: AsyncSession, table: Any, invitation_id: Any) -> Any:
    if not done:
      done.append(True)
      await act(session, table, invitation_id)
    return await real_claim(session, table, invitation_id)

  monkeypatch.setattr(pending_invites, "_claim_pending_invitation", claim)


async def company_invitation(session: AsyncSession, **invite: Any) -> tuple[UUID, UUID]:
  owner = await add_user(session, "owner@acme.se")
  company_id = await make_company(session, owner, active=False)
  return company_id, await add_company_invite(session, company_id, owner, email=invite.pop("email", INVITEE_EMAIL), **invite)


async def team_invitation(session: AsyncSession, **invite: Any) -> tuple[UUID, UUID]:
  admin = await add_user(session, "admin@byra.se")
  team_id = await add_team(session, admin)
  await add_member(session, team_id, admin, "owner")
  return team_id, await add_team_invite(session, team_id, admin, email=invite.pop("email", INVITEE_EMAIL), **invite)


class TestACompanyInvitationIsUsedOnce:
  async def test_lets_one_of_two_concurrent_accepts_through_the_other_is_refused_and_creates_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, invite_id = await company_invitation(session)

    async def the_other_request_wins(session: AsyncSession, _table: Any, _invite_id: Any) -> None:
      invite = await one(session, "SELECT id, company_id, role FROM company_invitations WHERE id = :i", i=invite_id)
      assert await pending_invites.redeem_company_invitation(session, user.id, invite) == "accepted"

    between_read_and_claim(monkeypatch, the_other_request_wins)
    response = await accept(client)
    # This request read the invitation as pending: the claim is what decided.
    assert response.status_code == 400
    assert response.json()["error"] == "Inbjudan är ogiltig."
    assert await company_members(session, company_id, user.id) == 1
    assert await status_of(session, "company_invitations", invite_id) == "accepted"

  async def test_refuses_a_later_accept_of_the_same_token_and_creates_nothing(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id, invite_id = await company_invitation(session)
    assert (await accept(client)).status_code == 200
    # Even with the membership gone again (the invitee was removed since), the spent token lets nobody back in.
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user.id})
    second = await accept(client)
    assert second.status_code == 400
    assert second.json()["error"] == "Inbjudan är ogiltig."
    assert await company_members(session, company_id, user.id) == 0
    assert await status_of(session, "company_invitations", invite_id) == "accepted"

  async def test_claims_only_a_row_that_is_still_pending_and_unexpired(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await company_invitation(session)
    statements: list[str] = []
    real_execute = AsyncSession.execute

    async def recording(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
      statements.append(str(statement))
      return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", recording)
    assert (await accept(client)).status_code == 200
    writes = [s for s in statements if s.startswith("UPDATE company_invitations")]
    assert writes == ["UPDATE company_invitations SET status = 'accepted' WHERE id = :id AND status = 'pending' AND expires_at > :now RETURNING id"]
    # The claim comes before the membership.
    claim = statements.index(writes[0])
    insert = next(i for i, s in enumerate(statements) if s.startswith("INSERT INTO company_members"))
    assert claim < insert

  async def test_refuses_an_expired_invitation_marked_expired_nothing_claimed_nobody_joined(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    company_id, invite_id = await company_invitation(session, expires_at=PAST)
    response = await accept(client)
    assert response.status_code == 410
    assert response.json()["error"] == "Inbjudan har gått ut."
    assert await status_of(session, "company_invitations", invite_id) == "expired"
    assert await company_members(session, company_id, user.id) == 0

  async def test_refuses_an_invitation_that_expires_between_the_read_and_the_claim(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, invite_id = await company_invitation(session)

    async def expire(session: AsyncSession, _table: Any, invitation_id: Any) -> None:
      await session.execute(text("UPDATE company_invitations SET expires_at = now() - interval '1 hour' WHERE id = :i"), {"i": invitation_id})

    between_read_and_claim(monkeypatch, expire)
    assert (await accept(client)).status_code == 400
    assert await company_members(session, company_id, user.id) == 0
    assert await status_of(session, "company_invitations", invite_id) == "pending"

  async def test_refuses_an_invitation_revoked_between_the_read_and_the_claim(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, invite_id = await company_invitation(session)

    async def revoke(session: AsyncSession, _table: Any, invitation_id: Any) -> None:
      await session.execute(text("UPDATE company_invitations SET status = 'revoked' WHERE id = :i"), {"i": invitation_id})

    between_read_and_claim(monkeypatch, revoke)
    assert (await accept(client)).status_code == 400
    assert await company_members(session, company_id, user.id) == 0
    assert await status_of(session, "company_invitations", invite_id) == "revoked"

  async def test_does_not_strand_the_invitation_when_the_membership_cannot_be_created(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, invite_id = await company_invitation(session)
    with monkeypatch.context() as patch:
      failed = fail_sql(patch, "INSERT INTO company_members")
      response = await accept(client)
    assert failed
    assert response.status_code == 500
    assert response.json()["error"] == "Kunde inte lägga till medlem."
    assert await company_members(session, company_id, user.id) == 0
    # Claimed, then given back: pending again, not accepted with nobody in.
    assert await status_of(session, "company_invitations", invite_id) == "pending"
    assert await one(session, "SELECT 1 FROM user_preferences WHERE user_id = :u AND active_company_id = :c", u=user.id, c=company_id) is None
    # The link still works on the next try.
    assert (await accept(client)).status_code == 200
    assert await company_members(session, company_id, user.id) == 1
    assert await status_of(session, "company_invitations", invite_id) == "accepted"

  async def test_gives_the_claim_back_only_from_accepted_so_it_cannot_reopen_anything_else(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    _, invite_id = await company_invitation(session)

    async def revoke_after_claim(session: AsyncSession, table: Any, invitation_id: Any) -> None:
      # Not in Accounted's suite as a database case: the release matches only the row its own claim moved.
      await session.execute(text("UPDATE company_invitations SET status = 'revoked' WHERE id = :i"), {"i": invitation_id})

    monkeypatch.setattr(pending_invites, "_release_invitation_claim", _released(pending_invites._release_invitation_claim, revoke_after_claim))
    with monkeypatch.context() as patch:
      fail_sql(patch, "INSERT INTO company_members")
      assert (await accept(client)).status_code == 500
    assert await status_of(session, "company_invitations", invite_id) == "revoked"

  async def test_answers_500_and_says_so_in_the_log_when_the_claim_cannot_be_given_back_either(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, invite_id = await company_invitation(session)
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(pending_invites.log, "error", lambda message, *args: logged.append((message, args[0] if args else {})))
    with monkeypatch.context() as patch:
      fail_sql(patch, "INSERT INTO company_members")
      failed_release = fail_sql(patch, "SET status = 'pending'")
      assert (await accept(client)).status_code == 500
    assert failed_release
    assert await company_members(session, company_id, user.id) == 0
    [(message, fields)] = [entry for entry in logged if "could not give the invitation claim back" in entry[0]]
    assert (fields["table"], fields["invitationId"]) == ("company_invitations", str(invite_id))
    assert message.startswith("[pending-invites]")

  async def test_treats_an_existing_membership_as_the_invitation_fulfilled_409_and_the_token_is_spent(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    company_id, invite_id = await company_invitation(session)
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": company_id, "u": user.id})
    response = await accept(client)
    assert response.status_code == 409
    assert response.json()["error"] == "Du är redan medlem."
    assert await company_members(session, company_id, user.id) == 1
    assert await status_of(session, "company_invitations", invite_id) == "accepted"

  async def test_keeps_the_existing_checks_ahead_of_the_claim_wrong_account_not_signed_in(
    self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession
  ) -> None:
    _, invite_id = await company_invitation(session, email="someone-else@test.se")
    assert (await accept(client)).status_code == 403
    assert (await anonymous(app, "POST", "/team/accept", json={"token": "abc"})).status_code == 401
    # Neither spent the invitation.
    assert await status_of(session, "company_invitations", invite_id) == "pending"


def _released(real: Any, after: Any) -> Any:
  async def release(session: AsyncSession, table: Any, invitation_id: Any) -> None:
    await after(session, table, invitation_id)
    await real(session, table, invitation_id)

  return release


class TestAByraTeamInvitationIsUsedOnce:
  async def test_lets_one_of_two_concurrent_accepts_through_the_other_is_refused_and_creates_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    team_id, invite_id = await team_invitation(session)

    async def the_other_request_wins(session: AsyncSession, table: Any, invitation_id: Any) -> None:
      async def insert() -> Any:
        return (
          await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member') RETURNING id"), {"t": team_id, "u": user.id})
        ).scalar_one()

      assert (await pending_invites._redeem_invitation(session, table, invitation_id, insert)).status == "accepted"

    between_read_and_claim(monkeypatch, the_other_request_wins)
    response = await accept(client)
    assert response.status_code == 400
    assert response.json()["error"] == "Inbjudan är ogiltig."
    assert await team_members(session, team_id, user.id) == 1
    assert await status_of(session, "team_invitations", invite_id) == "accepted"

  async def test_refuses_a_later_accept_of_the_same_token_and_creates_nothing(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id, _ = await team_invitation(session)
    assert (await accept(client)).status_code == 200
    # Removed from the byrå since: the spent token lets nobody back in.
    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})
    second = await accept(client)
    assert second.status_code == 400
    assert second.json()["error"] == "Inbjudan är ogiltig."
    assert await team_members(session, team_id, user.id) == 0

  async def test_claims_only_a_row_that_is_still_pending_and_unexpired(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await team_invitation(session)
    statements: list[str] = []
    real_execute = AsyncSession.execute

    async def recording(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
      statements.append(str(statement))
      return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", recording)
    assert (await accept(client)).status_code == 200
    writes = [s for s in statements if s.startswith("UPDATE team_invitations")]
    assert writes == ["UPDATE team_invitations SET status = 'accepted' WHERE id = :id AND status = 'pending' AND expires_at > :now RETURNING id"]

  async def test_refuses_an_expired_invitation_marked_expired_nothing_claimed_nobody_joined(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    team_id, invite_id = await team_invitation(session, expires_at=PAST)
    response = await accept(client)
    assert response.status_code == 410
    assert response.json()["error"] == "Inbjudan har gått ut."
    assert await status_of(session, "team_invitations", invite_id) == "expired"
    assert await team_members(session, team_id, user.id) == 0

  async def test_does_not_strand_the_invitation_when_the_membership_cannot_be_created(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    team_id, invite_id = await team_invitation(session)
    with monkeypatch.context() as patch:
      fail_sql(patch, "INSERT INTO team_members")
      response = await accept(client)
    assert response.status_code == 500
    assert response.json()["error"] == "Kunde inte lägga till medlem."
    assert await team_members(session, team_id, user.id) == 0
    assert await status_of(session, "team_invitations", invite_id) == "pending"
    assert (await accept(client)).status_code == 200
    assert await team_members(session, team_id, user.id) == 1
    assert await status_of(session, "team_invitations", invite_id) == "accepted"

  async def test_treats_an_existing_membership_as_the_invitation_fulfilled_409_and_the_token_is_spent(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    team_id, invite_id = await team_invitation(session)
    await add_member(session, team_id, user.id, "member")
    assert (await accept(client)).status_code == 409
    assert await team_members(session, team_id, user.id) == 1
    assert await status_of(session, "team_invitations", invite_id) == "accepted"
