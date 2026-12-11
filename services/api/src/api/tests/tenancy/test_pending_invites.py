"""Port of src/lib/company/__tests__/pending-invites.test.ts (35 cases).

The queued service-client mock becomes invitation, team and membership rows in the test database; a queued insert
error becomes a temporary trigger raising with that SQLSTATE, and a failed query the table renamed inside the test
transaction. hashInviteToken is auth's stub, faked as the TS mocked it (`hash-<token>`). A claim another request won is
a trigger that skips the claim's UPDATE (no row comes back), as an invitation already moved off pending does; the
TS's asserted write order is asserted by the rows each write leaves."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth import service as auth_service
from api.companies import pending_invites
from api.companies.pending_invites import (
  TeamInviteAcceptOutcome,
  accept_pending_invite_by_token,
  accept_pending_team_invite_by_token,
  has_pending_invite_for_email,
  redeem_company_invitation,
)
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.fixtures.pg import set_active_company as set_preference
from api.tests.tenancy.conftest import new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EMAIL = "invitee@test.se"
TOKEN = "tok"


def future() -> datetime:
  return datetime.now(UTC) + timedelta(days=1)


def past() -> datetime:
  return datetime.now(UTC) - timedelta(days=1)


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
      {"c": company_id, "h": auth_service.hash_invite_token(TOKEN), "u": inviter, **values},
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
      {"t": team_id, "h": auth_service.hash_invite_token(TOKEN), "u": inviter, **values},
    )
  ).scalar_one()
  return invite_id, team_id


async def refuse_inserts(session: AsyncSession, table: str, sqlstate: str) -> None:
  await session.execute(
    text(f"CREATE FUNCTION pg_temp.refuse_{table}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'denied' USING ERRCODE = '{sqlstate}'; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER refuse_{table} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_{table}()"))


async def on_update(session: AsyncSession, table: str, when: str, body: str) -> None:
  """A BEFORE UPDATE trigger on `table` running `body` for the rows `when` (a condition on NEW) picks."""
  name = f"on_update_{table}"
  await session.execute(text(f"CREATE FUNCTION pg_temp.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF {when} THEN {body} END IF; RETURN NEW; END $$"))
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.{name}()"))


async def claim_lost(session: AsyncSession, table: str) -> None:
  """Another request won the claim: this request's claim moves no row."""
  await on_update(session, table, "NEW.status = 'accepted'", "RETURN NULL;")


async def member_role(session: AsyncSession, company_id: UUID, user_id: UUID) -> str | None:
  return (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
  ).scalar_one_or_none()


async def status_of(session: AsyncSession, table: str, invite_id: UUID) -> str:
  return (await session.execute(text(f"SELECT status FROM {table} WHERE id = :id"), {"id": invite_id})).scalar_one()


class Logged:
  def __init__(self) -> None:
    self.errors: list[tuple[Any, ...]] = []

  def error(self, *args: Any) -> None:
    self.errors.append(args)


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch) -> Logged:
  recorder = Logged()
  monkeypatch.setattr(pending_invites.log, "error", recorder.error)
  return recorder


async def redeem_invite(session: AsyncSession) -> tuple[UUID, SimpleNamespace]:
  invite_id, company_id = await company_invite(session)
  return company_id, SimpleNamespace(id=invite_id, company_id=company_id, role="admin")


# The claim that makes an invitation single-use (CASA 1.3.2). The behaviour across two requests is in
# test_team_accept_single_use; these pin the statements themselves.
class TestRedeemCompanyInvitation:
  async def test_claims_the_invitation_then_creates_the_membership(self, session: AsyncSession, user: User) -> None:
    company_id, invite = await redeem_invite(session)
    assert await redeem_company_invitation(session, user.id, invite) == "accepted"
    assert await status_of(session, "company_invitations", invite.id) == "accepted"
    row = (
      await session.execute(text("SELECT role, source FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user.id})
    ).one()
    assert (row.role, row.source) == ("admin", "direct")

  async def test_creates_nothing_when_the_claim_comes_back_empty(self, session: AsyncSession, user: User) -> None:
    company_id, invite = await redeem_invite(session)
    await claim_lost(session, "company_invitations")
    assert await redeem_company_invitation(session, user.id, invite) == "gone"
    assert await member_role(session, company_id, user.id) is None

  async def test_creates_nothing_when_the_claim_itself_fails_and_gives_nothing_back(self, session: AsyncSession, user: User, logged: Logged) -> None:
    company_id, invite = await redeem_invite(session)
    await on_update(session, "company_invitations", "true", "RAISE EXCEPTION 'boom';")
    assert await redeem_company_invitation(session, user.id, invite) == "error"
    assert await member_role(session, company_id, user.id) is None
    # Not claimed by this request, so there is no claim of its own to undo.
    assert await status_of(session, "company_invitations", invite.id) == "pending"

  async def test_gives_the_claim_back_when_the_membership_insert_fails(self, session: AsyncSession, user: User, logged: Logged) -> None:
    company_id, invite = await redeem_invite(session)
    await refuse_inserts(session, "company_members", "42501")
    assert await redeem_company_invitation(session, user.id, invite) == "error"
    assert await member_role(session, company_id, user.id) is None
    assert await status_of(session, "company_invitations", invite.id) == "pending"

  async def test_keeps_the_claim_when_the_membership_already_exists(self, session: AsyncSession, user: User) -> None:
    company_id, invite = await redeem_invite(session)
    await insert_company_member(session, company_id, user.id, "member")
    assert await redeem_company_invitation(session, user.id, invite) == "already_member"
    assert await status_of(session, "company_invitations", invite.id) == "accepted"

  async def test_reports_a_release_that_fails_too_without_throwing(self, session: AsyncSession, user: User, logged: Logged) -> None:
    _, invite = await redeem_invite(session)
    await refuse_inserts(session, "company_members", "42501")
    await on_update(session, "company_invitations", "NEW.status = 'pending'", "RAISE EXCEPTION 'still down';")
    assert await redeem_company_invitation(session, user.id, invite) == "error"
    released = [args for args in logged.errors if "could not give the invitation claim back" in str(args[0])]
    assert len(released) == 1
    assert released[0][1]["table"] == "company_invitations"
    assert released[0][1]["invitationId"] == str(invite.id)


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

  async def test_returns_false_and_creates_nothing_when_another_request_won_the_claim(self, session: AsyncSession, user: User) -> None:
    _, company_id = await company_invite(session)
    await claim_lost(session, "company_invitations")
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is False
    assert await member_role(session, company_id, user.id) is None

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

  async def test_returns_false_on_a_non_duplicate_membership_insert_error_with_the_invitation_pending_again(self, session: AsyncSession, user: User) -> None:
    invite_id, _ = await company_invite(session)
    await refuse_inserts(session, "company_members", "42501")
    assert await accept_pending_invite_by_token(session, user.id, EMAIL, TOKEN) is False
    assert await status_of(session, "company_invitations", invite_id) == "pending"
    prefs = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one_or_none()
    assert prefs is None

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
    # Claimed: the invitation is spent.
    status = (await session.execute(text("SELECT status FROM team_invitations WHERE team_id = :t"), {"t": team_id})).scalar_one()
    assert status == "accepted"

  async def test_reports_invalid_and_creates_nothing_when_another_request_won_the_claim(self, session: AsyncSession, user: User) -> None:
    _, team_id = await team_invite(session)
    await claim_lost(session, "team_invitations")
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("invalid")
    members = (await session.execute(text("SELECT count(*) FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})).scalar_one()
    assert members == 0

  async def test_accepts_a_byra_with_no_companies_without_setting_an_active_company(self, session: AsyncSession, user: User) -> None:
    _, team_id = await team_invite(session)
    outcome = await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN)
    assert outcome == TeamInviteAcceptOutcome("accepted", team_id=str(team_id), team_name="Byrån")
    prefs = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one_or_none()
    assert prefs is None

  async def chosen_companies_invite(self, session: AsyncSession, role: str, *, gone: bool = True) -> tuple[UUID, UUID, UUID]:
    """A member/admin invitation choosing a client company of the team and (gone) one that left it; returns
    (team id, the client company, the company that left)."""
    inviter = await insert_user(session)
    team_id = await new_team(session, inviter, kind="byra", name="Byrån")
    client = await insert_company(session, inviter, team_id=team_id)
    left = await insert_company(session, inviter)
    chosen = [client, left] if gone else [client]
    await session.execute(
      text("""
        INSERT INTO team_invitations (team_id, email, role, token_hash, invited_by, status, expires_at, company_ids)
        VALUES (:t, :email, :role, :h, :u, 'pending', :x, CAST(:ids AS uuid[]))
      """),
      {"t": team_id, "email": EMAIL, "role": role, "h": auth_service.hash_invite_token(TOKEN), "u": inviter, "x": future(), "ids": chosen},
    )
    return team_id, client, left

  async def test_drops_chosen_companies_that_left_the_team_and_grants_the_rest(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    team_id, client, _ = await self.chosen_companies_invite(session, "member")
    granted: list[tuple[Any, list[str]]] = []
    original = pending_invites.set_team_member_companies

    async def recording(session_: AsyncSession, member_id: Any, company_ids: Any) -> None:
      granted.append((member_id, list(company_ids)))
      await original(session_, member_id, company_ids)

    monkeypatch.setattr(pending_invites, "set_team_member_companies", recording)
    outcome = await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN)
    assert outcome.status == "accepted"
    member_id = (await session.execute(text("SELECT id FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})).scalar_one()
    assert granted == [(member_id, [str(client)])]

  async def test_fails_closed_when_the_chosen_companies_cannot_be_granted_no_company_no_fallback_to_all(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch, logged: Logged
  ) -> None:
    team_id, _, _ = await self.chosen_companies_invite(session, "member", gone=False)

    async def failing(*_: Any) -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(pending_invites, "set_team_member_companies", failing)
    outcome = await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN)
    assert outcome.status == "accepted"
    all_companies = (
      await session.execute(text("SELECT all_companies FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})
    ).scalar_one()
    assert all_companies is False
    # No company is reachable, so none becomes the active one.
    prefs = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one_or_none()
    assert prefs is None

  async def test_ignores_chosen_companies_on_an_admin_invite_admins_have_every_company(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # A hand-edited row: the CHECK keeps chosen companies to member invitations.
    await session.execute(text("ALTER TABLE team_invitations DROP CONSTRAINT IF EXISTS team_invitations_company_ids_member_only"))
    team_id, _, _ = await self.chosen_companies_invite(session, "admin", gone=False)
    calls: list[Any] = []

    async def recording(*args: Any) -> None:
      calls.append(args)

    monkeypatch.setattr(pending_invites, "set_team_member_companies", recording)
    await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN)
    row = (await session.execute(text("SELECT role, all_companies FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})).one()
    assert (row.role, row.all_companies) == ("admin", True)
    assert calls == []

  async def test_caps_the_role_a_member_invite_never_becomes_owner(self, session: AsyncSession, user: User) -> None:
    # A hand-edited row: the invite schema (and its CHECK) never issue an owner invitation.
    await session.execute(text("ALTER TABLE team_invitations DROP CONSTRAINT IF EXISTS team_invitations_role_check"))
    _, team_id = await team_invite(session, role="owner")
    await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN)
    role = (await session.execute(text("SELECT role FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})).scalar_one()
    assert role == "member"

  async def test_reports_already_member_on_a_duplicate_membership_with_the_invitation_spent(self, session: AsyncSession, user: User) -> None:
    invite_id, team_id = await team_invite(session)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"), {"t": team_id, "u": user.id})
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("already_member")
    assert await status_of(session, "team_invitations", invite_id) == "accepted"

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

  async def test_reports_error_on_a_non_duplicate_membership_insert_failure_with_the_invitation_pending_again(self, session: AsyncSession, user: User) -> None:
    invite_id, _ = await team_invite(session)
    await refuse_inserts(session, "team_members", "42501")
    assert await accept_pending_team_invite_by_token(session, user.id, EMAIL, TOKEN) == TeamInviteAcceptOutcome("error")
    assert await status_of(session, "team_invitations", invite_id) == "pending"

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
