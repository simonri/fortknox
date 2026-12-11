"""Invite-recovery helpers for the onboarding surfaces (port of src/lib/company/pending-invites.ts;
acceptPendingTeamInviteByToken was ported early by tenancy.api.02 for POST /team/accept, and the file brought to the
pin early by tenancy.delta.02 for the single-use claim).

An invited user who lands on /onboarding or /select-company without membership (link opened on another device,
cookie expired, transient failure) is healed here instead of being funneled into creating a company.

An invitation is used once (CASA 1.3.2). Every acceptance spends it through the same claim: one conditional UPDATE
moves the row from pending to accepted while it is still pending and unexpired, and only the call that moved it
creates the membership. A second use of the token finds nothing to claim and creates nothing.

Team invites: the single server-side implementation of team-invite acceptance, shared by POST /team/accept, the auth
callback and the onboarding recovery: a pending, unexpired invitation on a team whose kind is 'byra', whose email
matches the authenticated user. It claims the invitation, inserts team_members with the capped role (invitations never
mint owners; the DB sync trigger then grants membership in every company of the team, or the invitation's chosen
companies are granted), and points a company-less user at the first company they can reach. Never raises.
"""

from collections.abc import Awaitable, Callable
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
from api.companies.member_company_access import filter_team_client_company_ids, set_team_member_companies

log = create_logger("pending-invites")

type TeamInviteAcceptStatus = Literal["accepted", "already_member", "invalid", "expired", "wrong_email", "error"]

type InvitationTable = Literal["company_invitations", "team_invitations"]

# What spending an invitation came to:
#   accepted        this call claimed the invitation and created the membership;
#   already_member  this call claimed it and the membership already existed (23505): fulfilled, stays spent;
#   gone            the claim found nothing to take (accepted, revoked or expired after it was read): nothing created;
#   error           the claim or the membership insert failed: nothing created, a claim taken has been given back.
type InvitationRedeemStatus = Literal["accepted", "already_member", "gone", "error"]


@dataclass(frozen=True, slots=True)
class TeamInviteAcceptOutcome:
  status: TeamInviteAcceptStatus
  team_id: str | None = None
  team_name: str | None = None


@dataclass(frozen=True, slots=True)
class InvitationRedeemOutcome:
  status: InvitationRedeemStatus
  membership: Any = None


def sqlstate(error: BaseException) -> str | None:
  """The Postgres error code of a driver error."""
  fields = database_error_fields(error)
  return fields["code"] if fields is not None else None


async def _claim_pending_invitation(session: AsyncSession, table: InvitationTable, invitation_id: Any) -> Literal["claimed", "gone", "error"]:
  """claimPendingInvitation: the one write that spends the token. Moves the row from pending to accepted only while it
  is still pending and unexpired, and returns the row it moved; Postgres lets exactly one of two concurrent statements
  match. No row back means there was nothing left to spend."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(f"UPDATE {table} SET status = 'accepted' WHERE id = :id AND status = 'pending' AND expires_at > :now RETURNING id"),
          {"id": invitation_id, "now": datetime.now(UTC)},
        )
      ).all()
  except SQLAlchemyError as e:
    log.error("[pending-invites] invitation claim failed", {"table": table, "invitationId": str(invitation_id), "error": e})  # noqa: TRY400 - console.error, as the TS logged it
    return "error"
  return "claimed" if rows else "gone"


async def _release_invitation_claim(session: AsyncSession, table: InvitationTable, invitation_id: Any) -> None:
  """releaseInvitationClaim: give a claim back when the membership it was taken for could not be created, so the
  invitation is pending again and its link still works. Only the row this request moved is touched. A compensation,
  not a rollback: if it fails too, the invitation is left spent with no membership (logged; the inviter re-invites)."""
  try:
    async with session.begin_nested():
      await session.execute(text(f"UPDATE {table} SET status = 'pending' WHERE id = :id AND status = 'accepted'"), {"id": invitation_id})
  except SQLAlchemyError as e:
    log.error(  # noqa: TRY400 - console.error, as the TS logged it
      "[pending-invites] could not give the invitation claim back: it is spent without a membership",
      {"table": table, "invitationId": str(invitation_id), "error": e},
    )


async def _redeem_invitation(
  session: AsyncSession, table: InvitationTable, invitation_id: Any, insert_membership: Callable[[], Awaitable[Any]]
) -> InvitationRedeemOutcome:
  """redeemInvitation: claim the invitation, create the membership, and give the claim back if the membership could not
  be created. A membership that already exists (23505) fulfils the invitation, so the claim stands. Never raises."""
  claim = await _claim_pending_invitation(session, table, invitation_id)
  if claim == "gone":
    return InvitationRedeemOutcome("gone")
  if claim == "error":
    return InvitationRedeemOutcome("error")

  try:
    async with session.begin_nested():
      membership = await insert_membership()
  except PortStub:
    raise
  except Exception as e:
    if isinstance(e, IntegrityError) and sqlstate(e) == "23505":
      return InvitationRedeemOutcome("already_member")
    log.error("[pending-invites] membership insert failed", e)  # noqa: TRY400 - console.error, as the TS logged it
    await _release_invitation_claim(session, table, invitation_id)
    return InvitationRedeemOutcome("error")
  return InvitationRedeemOutcome("accepted", membership)


async def redeem_company_invitation(session: AsyncSession, user_id: Any, invite: Any) -> InvitationRedeemStatus:
  """redeemCompanyInvitation: the single claim-then-join used by POST /team/accept, the auth callback and the
  onboarding recovery. The caller has already checked what only it can answer (pending, unexpired, the signed-in
  user's address); this spends the token and creates the direct membership, or does neither."""

  async def insert() -> None:
    await session.execute(
      text("INSERT INTO company_members (company_id, user_id, role, source) VALUES (:c, :u, :r, 'direct')"),
      {"c": invite.company_id, "u": user_id, "r": invite.role},
    )

  return (await _redeem_invitation(session, "company_invitations", invite.id, insert)).status


async def accept_pending_team_invite_by_token(session: AsyncSession, user_id: Any, user_email: str | None, token: str) -> TeamInviteAcceptOutcome:
  """Accept a pending byrå-team invitation from a raw invite token (TeamInviteAcceptOutcome). A claim another request
  won reads as `invalid`, the answer for any invitation that is no longer pending."""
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
              SELECT ti.id, ti.team_id, ti.email, ti.role, ti.status, ti.expires_at, ti.company_ids, t.name AS team_name, t.kind AS team_kind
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
    # Chosen companies apply to members only (owners and admins always have every company); NULL means all.
    chosen_ids = [str(i) for i in invite.company_ids] if member_role == "member" and invite.company_ids else None

    async def insert() -> Any:
      return (
        await session.execute(
          text("INSERT INTO team_members (team_id, user_id, role, all_companies) VALUES (:t, :u, :r, :a) RETURNING id"),
          {"t": invite.team_id, "u": user_id, "r": member_role, "a": chosen_ids is None},
        )
      ).scalar_one()

    # Claim, then join. The claim is what spends the token: a second use finds nothing to claim and inserts nothing.
    redeemed = await _redeem_invitation(session, "team_invitations", invite.id, insert)
    if redeemed.status == "gone":
      return TeamInviteAcceptOutcome("invalid")
    if redeemed.status == "error":
      return TeamInviteAcceptOutcome("error")
    # 23505 = already a member: fulfilled and spent. Reported on its own to keep the route's long-standing 409; the
    # caller still treats it as success because the membership exists.
    if redeemed.status == "already_member":
      return TeamInviteAcceptOutcome("already_member")
    member_id = redeemed.membership

    # The chosen companies still on the team: one archived or moved since the invitation was sent is dropped rather
    # than failing the acceptance. A failed grant leaves the member in the byrå without companies, which the byrå sees
    # and can fix: it never falls back to every company.
    granted_ids: list[str] | None = None
    if chosen_ids:
      granted_ids = []
      try:
        async with session.begin_nested():
          still_on_team = await filter_team_client_company_ids(session, invite.team_id, chosen_ids)
          if not member_id:
            raise RuntimeError("team membership insert returned no id")
          if still_on_team:
            await set_team_member_companies(session, member_id, still_on_team)
        granted_ids = still_on_team
      except PortStub:
        raise
      except Exception as e:
        granted_ids = []
        log.error("[pending-invites] granting the chosen companies failed", e)  # noqa: TRY400 - console.error, as the TS logged it

    # Point a company-less user at one of the companies they can reach; an existing active company is never hijacked.
    # Failed reads are null (the TS ignored their returned errors): no active company, no first company.
    try:
      async with session.begin_nested():
        active = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user_id})).scalar_one_or_none()
    except SQLAlchemyError:
      active = None
    if not active and (granted_ids is None or len(granted_ids) != 0):
      try:
        async with session.begin_nested():
          granted_filter = " AND id = ANY(CAST(:granted AS uuid[]))" if granted_ids is not None else ""
          first_company = (
            await session.execute(
              text(f"SELECT id FROM companies WHERE team_id = :t AND archived_at IS NULL{granted_filter} ORDER BY created_at ASC LIMIT 1"),
              {"t": invite.team_id, **({"granted": granted_ids} if granted_ids is not None else {})},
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

    return TeamInviteAcceptOutcome("accepted", team_id=str(invite.team_id), team_name=invite.team_name)
  except PortStub:
    raise
  except Exception as e:
    log.error("[pending-invites] team acceptance retry failed", e)  # noqa: TRY400 - console.error, as the TS logged it
    return TeamInviteAcceptOutcome("error")


async def accept_pending_invite_by_token(session: AsyncSession, user_id: Any, user_email: str | None, token: str) -> bool:
  """Retry company-invite acceptance from a raw invite token, as POST /team/accept accepts it: a pending, unexpired
  invitation whose email matches the user, spent through the same claim (redeem_company_invitation). True when the user
  is now a member of the invited company (an existing membership settles the invitation too); a token that is no valid
  company invite is tried as a byrå-team invite. Never raises; failures, and a claim another request won, return
  False."""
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

    # Claim, then join. An existing membership fulfils the invitation; a lost claim or a failed insert created nothing.
    outcome = await redeem_company_invitation(session, user_id, invite)
    if outcome not in ("accepted", "already_member"):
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
