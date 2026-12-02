"""Invite-recovery helpers for the onboarding surfaces (port of src/lib/company/pending-invites.ts;
acceptPendingTeamInviteByToken was ported early by tenancy.api.02 for POST /team/accept).

An invited user who lands on /onboarding or /select-company without membership (link opened on another device,
cookie expired, transient failure) is healed here instead of being funneled into creating a company.

Team invites: the single server-side implementation of team-invite acceptance, shared by POST /team/accept, the auth callback and
the onboarding recovery: a pending, unexpired invitation on a team whose kind is 'byra', whose email matches the
authenticated user. It inserts team_members with the capped role (invitations never mint owners; the DB sync trigger
then grants membership in every company of the team), points a company-less user at the team's first non-archived
company, and marks the invitation accepted. Never raises.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import service as auth_service
from api.common.js_error import database_error_fields
from api.common.logger import create_logger
from api.common.port_stub import PortStub

log = create_logger("pending-invites")

type TeamInviteAcceptStatus = Literal["accepted", "already_member", "invalid", "expired", "wrong_email", "error"]


@dataclass(frozen=True, slots=True)
class TeamInviteAcceptOutcome:
  status: TeamInviteAcceptStatus
  team_id: str | None = None
  team_name: str | None = None


def sqlstate(error: BaseException) -> str | None:
  """The Postgres error code of a driver error."""
  fields = database_error_fields(error)
  return fields["code"] if fields is not None else None


async def accept_pending_team_invite_by_token(session: AsyncSession, user_id: Any, user_email: str | None, token: str) -> TeamInviteAcceptOutcome:
  """Accept a pending byrå-team invitation from a raw invite token (TeamInviteAcceptOutcome)."""
  if not user_email:
    return TeamInviteAcceptOutcome("invalid")
  try:
    token_hash = auth_service.hash_invite_token(token)
    # A failed read is no row (the TS ignored the returned error): 'invalid'.
    try:
      async with session.begin_nested():
        rows = (
          await session.execute(
            text("""
              SELECT ti.id, ti.team_id, ti.email, ti.role, ti.status, ti.expires_at, t.name AS team_name, t.kind AS team_kind
              FROM team_invitations ti LEFT JOIN teams t ON t.id = ti.team_id
              WHERE ti.token_hash = :h LIMIT 2
            """),
            {"h": token_hash},
          )
        ).all()
    except SQLAlchemyError:
      rows = []
    # .single(): anything but exactly one row reads as none.
    invite = rows[0] if len(rows) == 1 else None

    # Invitations exist for byrå teams only: a personal-team token is indistinguishable from an invalid one.
    if invite is None or invite.team_kind != "byra" or invite.status != "pending":
      return TeamInviteAcceptOutcome("invalid")

    if invite.expires_at < datetime.now(UTC):
      # The TS ignored the update's returned error: 'expired' either way.
      try:
        async with session.begin_nested():
          await session.execute(text("UPDATE team_invitations SET status = 'expired' WHERE id = :id"), {"id": invite.id})
      except SQLAlchemyError:
        pass
      return TeamInviteAcceptOutcome("expired")

    if user_email.lower() != invite.email.lower():
      return TeamInviteAcceptOutcome("wrong_email")

    # Invitations never mint team owners (re-checked against hand-edited rows).
    member_role = "admin" if invite.role == "admin" else "member"
    try:
      async with session.begin_nested():
        await session.execute(
          text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r)"), {"t": invite.team_id, "u": user_id, "r": member_role}
        )
    except IntegrityError as e:
      # 23505: already a member. Left unsettled (the route's 409); callers treat it as success.
      if sqlstate(e) == "23505":
        return TeamInviteAcceptOutcome("already_member")
      log.error("[pending-invites] team membership insert failed", e)  # noqa: TRY400 - console.error, as the TS logged it
      return TeamInviteAcceptOutcome("error")
    except SQLAlchemyError as e:
      log.error("[pending-invites] team membership insert failed", e)  # noqa: TRY400 - console.error, as the TS logged it
      return TeamInviteAcceptOutcome("error")

    # Point a company-less user at one of the team's companies; an existing active company is never hijacked.
    # Failed reads are null (the TS ignored their returned errors): no active company, no first company.
    try:
      async with session.begin_nested():
        active = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user_id})).scalar_one_or_none()
    except SQLAlchemyError:
      active = None
    if not active:
      try:
        async with session.begin_nested():
          first_company = (
            await session.execute(
              text("SELECT id FROM companies WHERE team_id = :t AND archived_at IS NULL ORDER BY created_at ASC LIMIT 1"), {"t": invite.team_id}
            )
          ).scalar_one_or_none()
      except SQLAlchemyError:
        first_company = None
      if first_company is not None:
        try:
          async with session.begin_nested():
            await session.execute(
              text("""
                INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
                ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
              """),
              {"u": user_id, "c": first_company},
            )
        except SQLAlchemyError as e:
          log.error("[pending-invites] failed to set active company", e)  # noqa: TRY400 - console.error, as the TS logged it

    # The membership exists; the TS ignored the status update's returned error.
    try:
      async with session.begin_nested():
        await session.execute(text("UPDATE team_invitations SET status = 'accepted' WHERE id = :id"), {"id": invite.id})
    except SQLAlchemyError:
      pass

    return TeamInviteAcceptOutcome("accepted", team_id=str(invite.team_id), team_name=invite.team_name)
  except PortStub:
    raise
  except Exception as e:
    log.error("[pending-invites] team acceptance retry failed", e)  # noqa: TRY400 - console.error, as the TS logged it
    return TeamInviteAcceptOutcome("error")


async def accept_pending_invite_by_token(session: AsyncSession, user_id: Any, user_email: str | None, token: str) -> bool:
  """Retry company-invite acceptance from a raw invite token, as POST /team/accept accepts it: a pending, unexpired
  invitation whose email matches the user. True when the user is now a member of the invited company (an existing
  membership settles the invitation too); a token that is no valid company invite is tried as a byrå-team invite.
  Never raises; failures return False."""
  if not user_email:
    return False
  try:
    token_hash = auth_service.hash_invite_token(token)
    try:
      async with session.begin_nested():
        rows = (
          await session.execute(
            text("SELECT id, company_id, email, role, status, expires_at FROM company_invitations WHERE token_hash = :h LIMIT 2"), {"h": token_hash}
          )
        ).all()
    except SQLAlchemyError:
      rows = []
    invite = rows[0] if len(rows) == 1 else None

    if invite is None or invite.status != "pending" or invite.expires_at < datetime.now(UTC) or user_email.lower() != invite.email.lower():
      # Not a (valid) company invite for this token: it may be a byrå-team invite.
      team_outcome = await accept_pending_team_invite_by_token(session, user_id, user_email, token)
      return team_outcome.status in ("accepted", "already_member")

    try:
      async with session.begin_nested():
        await session.execute(
          text("INSERT INTO company_members (company_id, user_id, role, source) VALUES (:c, :u, :r, 'direct')"),
          {"c": invite.company_id, "u": user_id, "r": invite.role},
        )
    except SQLAlchemyError as e:
      # 23505 = already a member: the invitation is fulfilled, settle it below.
      if sqlstate(e) != "23505":
        log.error("[pending-invites] membership insert failed", e)  # noqa: TRY400 - console.error, as the TS logged it
        return False

    # Non-fatal on failure: the active-company resolution falls back to the membership.
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
            ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
          """),
          {"u": user_id, "c": invite.company_id},
        )
    except SQLAlchemyError as e:
      log.error("[pending-invites] failed to set active company", e)  # noqa: TRY400 - console.error, as the TS logged it

    # The TS ignored the status update's returned error.
    try:
      async with session.begin_nested():
        await session.execute(text("UPDATE company_invitations SET status = 'accepted' WHERE id = :id"), {"id": invite.id})
    except SQLAlchemyError:
      pass
    return True
  except PortStub:
    raise
  except Exception as e:
    log.error("[pending-invites] acceptance retry failed", e)  # noqa: TRY400 - console.error, as the TS logged it
    return False


async def has_pending_invite_for_email(session: AsyncSession, email: str) -> bool:
  """True when a pending, unexpired invitation exists for this email in either the company or the byrå-team invite
  table (emails are lowercased at creation). Tells a tokenless invitee apart from a first-time user. Never raises."""
  from api.common.zod import js_trim

  normalized = js_trim(email).lower()
  now = datetime.now(UTC)
  try:
    # Company invites first, then byrå-team invites; a failed read is no rows (the TS ignored the returned errors).
    for table in ("company_invitations", "team_invitations"):
      try:
        async with session.begin_nested():
          found = (
            await session.execute(
              text(f"SELECT id FROM {table} WHERE email = :e AND status = 'pending' AND expires_at > :now LIMIT 1"),
              {"e": normalized, "now": now},
            )
          ).first()
      except SQLAlchemyError:
        found = None
      if found is not None:
        return True
    return False
  except Exception as e:
    log.error("[pending-invites] pending lookup failed", e)  # noqa: TRY400 - console.error, as the TS logged it
    return False


type InvitationRedeemStatus = Literal["accepted", "already_member", "gone", "error"]


async def redeem_company_invitation(session: AsyncSession, user_id: Any, invite: Any) -> InvitationRedeemStatus:
  """Redeem a company invitation for a user: the single claim-then-join of POST /team/accept, the auth callback and
  the onboarding recovery (the caller has checked pending, unexpired and the invitee's address). Stub of
  src/lib/company/pending-invites.ts:redeemCompanyInvitation until tenancy brings this module to f55bc8614
  (docs/port/manifest/stubs/auth.csv)."""
  raise PortStub("src/lib/company/pending-invites.ts:redeemCompanyInvitation")
