"""Port of src/lib/company/__tests__/pending-invites.test.ts (24 cases).

The queued service-client mock becomes invitation, team and membership rows in the test database; a queued insert
error becomes a temporary trigger raising with that SQLSTATE, and a failed query the table renamed inside the test
transaction. hashInviteToken is auth's stub, faked as the TS mocked it (`hash-<token>`)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth import service as auth_service
from api.companies.pending_invites import (
  TeamInviteAcceptOutcome,
  accept_pending_invite_by_token,
  accept_pending_team_invite_by_token,
  has_pending_invite_for_email,
)
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.fixtures.pg import set_active_company as set_preference
from api.tests.tenancy.conftest import fake_while_stubbed, new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EMAIL = "invitee@test.se"
TOKEN = "tok"


def future() -> datetime:
  return datetime.now(UTC) + timedelta(days=1)


def past() -> datetime:
  return datetime.now(UTC) - timedelta(days=1)


@pytest.fixture(autouse=True)
def hashed(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, auth_service, "hash_invite_token", lambda t: f"hash-{t}", "x")


async def company_invite(session: AsyncSession, **overrides: Any) -> tuple[UUID, UUID]:
  """A pending admin invitation to a fresh company (pendingInvite()); returns (invitation id, company id)."""
  inviter = await insert_user(session)
  company_id = await insert_company(session, inviter)
  await insert_company_member(session, company_id, inviter, "owner")
  values = {"email": EMAIL, "role": "admin", "status": "pending", "expires_at": future(), **overrides}
  invite_id = (
    await session.execute(
      text("""
        INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, status, expires_at)
        VALUES (:c, :email, :role, :h, :u, :status, :expires_at) RETURNING id
      """),
      {"c": company_id, "h": f"hash-{TOKEN}", "u": inviter, **values},
    )
  ).scalar_one()
  return invite_id, company_id


async def team_invite(session: AsyncSession, *, kind: str = "byra", name: str = "Byrån", **overrides: Any) -> tuple[UUID, UUID]:
  """A pending admin invitation to a byrå team (teamInvite()); returns (invitation id, team id)."""
  inviter = await insert_user(session)
  team_id = await new_team(session, inviter, kind=kind, name=name)
  values = {"email": EMAIL, "role": "admin", "status": "pending", "expires_at": future(), **overrides}
  invite_id = (
    await session.execute(
      text("""
        INSERT INTO team_invitations (team_id, email, role, token_hash, invited_by, status, expires_at)
        VALUES (:t, :email, :role, :h, :u, :status, :expires_at) RETURNING id
      """),
      {"t": team_id, "h": f"hash-{TOKEN}", "u": inviter, **values},
    )
  ).scalar_one()
  return invite_id, team_id


async def refuse_inserts(session: AsyncSession, table: str, sqlstate: str) -> None:
  await session.execute(
    text(f"CREATE FUNCTION pg_temp.refuse_{table}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'denied' USING ERRCODE = '{sqlstate}'; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER refuse_{table} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_{table}()"))


async def member_role(session: AsyncSession, company_id: UUID, user_id: UUID) -> str | None:
  return (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
  ).scalar_one_or_none()


async def status_of(session: AsyncSession, table: str, invite_id: UUID) -> str:
  return (await session.execute(text(f"SELECT status FROM {table} WHERE id = :id"), {"id": invite_id})).scalar_one()


class TestAcceptPendingInviteByToken:
  async def test_accepts_a_valid_pending_invite(self, session: AsyncSession, user: User) -> None:
    invite_id, company_id = await company_invite(session)
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is True
    assert await member_role(session, company_id, user.id) == "admin"
    assert await status_of(session, "company_invitations", invite_id) == "accepted"
    prefs = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one()
    assert prefs == company_id

  async def test_treats_an_existing_membership_as_fulfilled(self, session: AsyncSession, user: User) -> None:
    invite_id, company_id = await company_invite(session)
    await insert_company_member(session, company_id, user.id, "member")
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is True
    assert await status_of(session, "company_invitations", invite_id) == "accepted"

  async def test_rejects_when_the_invitation_is_not_found(self, session: AsyncSession, user: User) -> None:
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is False

  async def test_rejects_a_non_pending_invitation(self, session: AsyncSession, user: User) -> None:
    await company_invite(session, status="accepted")
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is False

  async def test_rejects_an_expired_invitation(self, session: AsyncSession, user: User) -> None:
    await company_invite(session, expires_at=past())
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is False

  async def test_rejects_when_the_email_does_not_match(self, session: AsyncSession, user: User) -> None:
    await company_invite(session, email="other@test.se")
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is False

  async def test_matches_emails_case_insensitively(self, session: AsyncSession, user: User) -> None:
    # Invitation emails are stored lowercase (CHECK); the account's address carries the case here.
    _, company_id = await company_invite(session)
    assert await accept_pending_invite_by_token(session, user.id, "Invitee@Test.se", TOKEN) is True
    assert await member_role(session, company_id, user.id) == "admin"

  async def test_rejects_when_the_user_has_no_email(self, session: AsyncSession, user: User) -> None:
    await company_invite(session)
    assert await accept_pending_invite_by_token(session, user.id, None, TOKEN) is False

  async def test_returns_false_on_a_non_duplicate_membership_insert_error(self, session: AsyncSession, user: User) -> None:
    await company_invite(session)
    await refuse_inserts(session, "company_members", "42501")
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is False

  async def test_falls_back_to_the_team_invite_when_the_token_is_not_a_company_invite(self, session: AsyncSession, user: User) -> None:
    existing = await insert_company(session, user.id)
    await insert_company_member(session, existing, user.id, "owner")
    await set_preference(session, user.id, existing)
    invite_id, team_id = await team_invite(session)
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is True
    assert await status_of(session, "team_invitations", invite_id) == "accepted"
    role = (await session.execute(text("SELECT role FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})).scalar_one()
    assert role == "admin"


class TestAcceptPendingTeamInviteByToken:
  async def test_accepts_a_valid_byra_team_invite_and_points_a_company_less_user_at_the_first_company(self, session: AsyncSession, user: User) -> None:
    _, team_id = await team_invite(session)
    owner = (await session.execute(text("SELECT created_by FROM teams WHERE id = :t"), {"t": team_id})).scalar_one()
    first = await insert_company(session, owner, team_id=team_id)
    outcome = await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN)
    assert outcome == TeamInviteAcceptOutcome("accepted", team_id=str(team_id), team_name="Byrån")
    prefs = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one()
    assert prefs == first

  async def test_accepts_a_byra_with_no_companies_without_setting_an_active_company(self, session: AsyncSession, user: User) -> None:
    _, team_id = await team_invite(session)
    outcome = await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN)
    assert outcome == TeamInviteAcceptOutcome("accepted", team_id=str(team_id), team_name="Byrån")
    prefs = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one_or_none()
    assert prefs is None

  async def test_caps_the_role_a_member_invite_never_becomes_owner(self, session: AsyncSession, user: User) -> None:
    # A hand-edited row: the invite schema (and its CHECK) never issue an owner invitation.
    await session.execute(text("ALTER TABLE team_invitations DROP CONSTRAINT IF EXISTS team_invitations_role_check"))
    _, team_id = await team_invite(session, role="owner")
    await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN)
    role = (await session.execute(text("SELECT role FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})).scalar_one()
    assert role == "member"

  async def test_reports_already_member_on_a_duplicate_membership(self, session: AsyncSession, user: User) -> None:
    _, team_id = await team_invite(session)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"), {"t": team_id, "u": user.id})
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("already_member")

  async def test_reports_expired_and_marks_the_invite_expired(self, session: AsyncSession, user: User) -> None:
    invite_id, _ = await team_invite(session, expires_at=past())
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("expired")
    assert await status_of(session, "team_invitations", invite_id) == "expired"

  async def test_reports_wrong_email_when_the_account_is_not_the_invited_one(self, session: AsyncSession, user: User) -> None:
    await team_invite(session, email="other@test.se")
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("wrong_email")

  async def test_reports_invalid_for_a_non_byra_team_a_missing_row_or_a_non_pending_invite(self, session: AsyncSession, user: User) -> None:
    await session.execute(text("ALTER TABLE team_invitations DISABLE TRIGGER USER"))
    invite_id, _ = await team_invite(session, kind="personal", name="X")
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("invalid")
    await session.execute(text("DELETE FROM team_invitations WHERE id = :id"), {"id": invite_id})
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("invalid")
    await team_invite(session, status="accepted")
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("invalid")

  async def test_reports_error_on_a_non_duplicate_membership_insert_failure(self, session: AsyncSession, user: User) -> None:
    await team_invite(session)
    await refuse_inserts(session, "team_members", "42501")
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("error")

  async def test_reports_invalid_when_the_user_has_no_email(self, session: AsyncSession) -> None:
    assert await accept_pending_team_invite_by_token(session, uuid4(), None, TOKEN) == TeamInviteAcceptOutcome("invalid")


class TestHasPendingInviteForEmail:
  async def test_returns_true_when_a_pending_invite_row_exists(self, session: AsyncSession) -> None:
    await company_invite(session)
    assert await has_pending_invite_for_email(session, "Invitee@Test.se") is True

  async def test_returns_false_when_there_are_no_rows(self, session: AsyncSession) -> None:
    assert await has_pending_invite_for_email(session, EMAIL) is False

  async def test_returns_true_when_only_a_byra_team_invite_exists(self, session: AsyncSession) -> None:
    await team_invite(session)
    assert await has_pending_invite_for_email(session, EMAIL) is True

  async def test_returns_false_when_neither_table_has_a_pending_invite(self, session: AsyncSession) -> None:
    await company_invite(session, status="accepted")
    await team_invite(session, expires_at=past())
    assert await has_pending_invite_for_email(session, EMAIL) is False

  async def test_returns_false_when_the_query_errors(self, session: AsyncSession) -> None:
    await company_invite(session)
    await session.execute(text("ALTER TABLE company_invitations RENAME TO company_invitations_unavailable"))
    await session.execute(text("ALTER TABLE team_invitations RENAME TO team_invitations_unavailable"))
    assert await has_pending_invite_for_email(session, EMAIL) is False
