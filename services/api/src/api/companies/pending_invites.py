"""Byrå-team invite acceptance (partial port of src/lib/company/pending-invites.ts, ported early by tenancy.api.02 for
POST /team/accept: acceptPendingTeamInviteByToken; the company-invite recovery and hasPendingInviteForEmail come
with tenancy.api.03).

The single server-side implementation of team-invite acceptance, shared by POST /team/accept, the auth callback and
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
