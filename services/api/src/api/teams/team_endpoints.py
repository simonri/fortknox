# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""Team routes (ports of src/app/api/team/**/route.ts, tenancy.api.02):

  GET/POST     /team/accept         invite info for the invite page (public) / accept a company or byrå-team invite
  POST         /team/invite         invite a consultant to a byrå team (team owner/admin)
  POST/DELETE  /team/invite/{id}    re-send / revoke a pending byrå-team invitation
  GET          /team/members        the roster of one of the caller's teams
  PATCH/DELETE /team/members/{id}   change a byrå team member's role / remove them

Team-scoped, not company-scoped: the invite, accept and roster routes authenticate the user (requireAuth) without an
active company, and the team owner/admin check is the authorization. Personal teams stay single-user shells (WL-08):
each route answers them with its own legacy message. Accounted read and wrote these tables through the service
client; the same rows are read here, and the writes run as the signed-in user, whose role the team and company
membership triggers allow exactly where these routes do.
"""

import functools
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import AfterValidator
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.auth import service as auth_service
from api.auth.schemas import UserInfo
from api.common.js_json import json_parse
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_json
from api.common.zod import OMIT, RefineCtx, ZodModel, ZodValidationError, ZString, email, js_trim, parse, trim, uuid, zod_refine
from api.companies.client_profile import read_prepared_profile
from api.companies.http import RouteUser, require_auth
from api.companies.member_company_access import (
  COMPANIES_OUTSIDE_TEAM_MESSAGE,
  MANAGERS_HAVE_ALL_COMPANIES_MESSAGE,
  ChosenCompanyIds,
  filter_team_client_company_ids,
  set_team_member_companies,
)
from api.companies.pending_invites import accept_pending_team_invite_by_token, redeem_company_invitation
from api.mail import service as mail_service
from api.mailer import send_invite
from api.postgres import DBSession
from api.teams.endpoints import router

log = create_logger("team/accept")


def _js_iso(value: datetime) -> str:
  """Date.prototype.toISOString(): UTC, milliseconds, Z."""
  return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _db_iso(value: Any) -> Any:
  """A timestamp read from the database, as PostgREST's JSON carried it."""
  return value.isoformat() if hasattr(value, "isoformat") else value


def _forbidden() -> JSONResponse:
  return JSONResponse({"error": "Behörighet saknas."}, status_code=403)


async def _email_exists(session: DBSession, email_address: str) -> Any:
  """The check_email_exists RPC's `data`: its answer, or null when the call failed."""
  try:
    return await mail_service.check_email_exists(session, email_address)
  except PortStub:
    raise
  except Exception:
    return None


async def _single(session: DBSession, sql: str, params: dict[str, Any]) -> Any:
  """`.single()`/`.maybeSingle()`: the one matching row, or None (no row, several rows, or a failed read)."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), params)).all()
  except SQLAlchemyError:
    return None
  return rows[0] if len(rows) == 1 else None


# ── /team/accept ─────────────────────────────────────────────────────────────────────────────────────────────

# One sentence per reason (lib/auth/invite-gone.ts); the invite page shows its own localized text and reads only
# `reason`.
INVITE_GONE_MESSAGE: dict[auth_service.InviteGoneReason, str] = {
  "used": "Inbjudan har redan använts. Var det du som tackade ja kan du logga in.",
  "used_other_account": (
    "Inbjudan har redan använts, och kontot du är inloggad med är inte med. Logga in med kontot som tackade ja eller be om en ny inbjudan."
  ),
  "revoked": "Inbjudan har dragits tillbaka. Be den som bjöd in dig att skicka en ny.",
  "expired": "Inbjudan har gått ut. Be den som bjöd in dig att skicka en ny.",
}


def _invite_gone(reason: auth_service.InviteGoneReason) -> JSONResponse:
  return JSONResponse({"error": INVITE_GONE_MESSAGE[reason], "reason": reason}, status_code=410)


async def _answer_settled_invite(
  session: DBSession,
  route_user: UserInfo | None,
  invite: Any,
  membership_table: Literal["company_members", "team_members"],
  membership_column: Literal["company_id", "team_id"],
  membership_id: Any,
  joined_type: Literal["company", "team"],
  joined_name: str,
) -> Response:
  """The answer for an invitation whose status is no longer 'pending'. The endpoint is public, so the answer carries the
  invitation's own state and nothing about other people: no e-mail, no name, and what is being joined only to the
  signed-in member the invitation made. An invitation is only ever accepted by the address it was sent to (POST checks
  it), so a signed-in caller with that address who still holds the membership has already joined: not an error."""
  if invite.status == "revoked":
    return _invite_gone("revoked")
  if invite.status == "expired":
    return _invite_gone("expired")

  # 'accepted'. An unreadable session is an anonymous caller: the answer then says the least.
  user = await require_auth(session, route_user)
  if isinstance(user, Response):
    return _invite_gone("used")

  if user.email is not None and user.email.lower() == invite.email.lower():
    member = await _single(
      session, f"SELECT user_id FROM {membership_table} WHERE {membership_column} = :id AND user_id = :u LIMIT 2", {"id": membership_id, "u": user.id}
    )
    if member is not None:
      return JSONResponse({"data": {"type": joined_type, "alreadyMember": True, "companyName": joined_name}})
  return _invite_gone("used_other_account")


@router.get("/team/accept", summary="Invite info for an invite token (public)", response_model=None)
async def get_invite_info(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """Validates an invite token (the X-Invite-Token header) and returns invite info for the invite page. The token is
  read from the header only: a request that carries `token` in its query string is refused, so the token never lands
  in a URL this application serves (CASA 2.1.1). Every answer is no-store: the URL is the same for every invitation,
  so a cache keyed on it must never keep one invitation's answer for the next. An invitation that is no longer pending
  answers 410 with a `reason`, or 200 `alreadyMember` for the signed-in person who already joined."""
  response = await _describe_invitation(request, route_session, route_user)
  response.headers["Cache-Control"] = "private, no-store"
  response.headers["Vary"] = auth_service.INVITE_TOKEN_HEADER
  return response


async def _describe_invitation(request: Request, route_session: DBSession, route_user: UserInfo | None) -> Response:
  if "token" in request.query_params:
    return JSONResponse({"error": "Ogiltig förfrågan: inbjudans kod skickas inte i adressen."}, status_code=400)
  token = js_trim(request.headers.get(auth_service.INVITE_TOKEN_HEADER) or "")
  if not token:
    return JSONResponse({"error": "Token saknas."}, status_code=400)
  token_hash = auth_service.hash_invite_token(token)

  company_invite = await _single(
    route_session,
    """
      SELECT ci.id, ci.email, ci.status, ci.expires_at, ci.company_id, ci.invited_by, c.name AS company_name
      FROM company_invitations ci LEFT JOIN companies c ON c.id = ci.company_id
      WHERE ci.token_hash = :h LIMIT 2
    """,
    {"h": token_hash},
  )
  if company_invite is not None:
    company_name = company_invite.company_name or "Företag"
    if company_invite.status != "pending":
      return await _answer_settled_invite(
        route_session, route_user, company_invite, "company_members", "company_id", company_invite.company_id, "company", company_name
      )
    expired = company_invite.expires_at < datetime.now(UTC)
    already_has_account = await _email_exists(route_session, company_invite.email)
    # The profile the client's byrå prepared, read on its own so a failed read only leaves the line off the page.
    prepared = await read_prepared_profile(route_session, company_invite.company_id, company_invite.invited_by)
    return JSONResponse(
      {
        "data": {
          "type": "company",
          "companyName": company_name,
          "email": company_invite.email,
          "expired": expired,
          "alreadyHasAccount": already_has_account,
          "preparedProfile": {"id": prepared.id, "name": prepared.name, "name_sv": prepared.name_sv} if prepared is not None else None,
        }
      }
    )

  # No company invitation for this token: try byrå-team invitations.
  team_invite = await _single(
    route_session,
    """
      SELECT ti.id, ti.team_id, ti.email, ti.role, ti.status, ti.expires_at, t.name AS team_name, t.kind AS team_kind
      FROM team_invitations ti LEFT JOIN teams t ON t.id = ti.team_id
      WHERE ti.token_hash = :h LIMIT 2
    """,
    {"h": token_hash},
  )
  # Kind gate: a personal-team token is indistinguishable from an invalid one on purpose.
  if team_invite is None or team_invite.team_kind != "byra":
    return JSONResponse({"error": "Inbjudan hittades inte eller är ogiltig."}, status_code=404)
  team_name = team_invite.team_name or "Team"
  if team_invite.status != "pending":
    return await _answer_settled_invite(route_session, route_user, team_invite, "team_members", "team_id", team_invite.team_id, "team", team_name)
  expired = team_invite.expires_at < datetime.now(UTC)
  already_has_account = await _email_exists(route_session, team_invite.email)
  return JSONResponse(
    {
      "data": {
        "type": "team",
        # companyName doubles as "what you are joining" for the invite page.
        "companyName": team_name,
        "teamName": team_name,
        "email": team_invite.email,
        "expired": expired,
        "alreadyHasAccount": already_has_account,
      }
    }
  )


@router.post("/team/accept", summary="Accept a company or byrå-team invitation", response_model=None)
async def accept_invite(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """Accepts a company or byrå-team invite after the user has signed up. An invitation is used once: both kinds are
  spent through the same claim (api.companies.pending_invites), and a second accept of the same token, concurrent or
  later, finds nothing to claim, is refused as an invitation that is no longer pending, and creates nothing."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  body = json_parse(await request.body())
  if body is None:
    # The TS read `body.token` on a JSON null, which threw (Next answered 500); any other non-object body read
    # `token` as undefined and answered 400.
    raise TypeError("Cannot read properties of null (reading 'token')")
  token = body.get("token") if isinstance(body, dict) else None
  if not token:
    return JSONResponse({"error": "Token saknas."}, status_code=400)
  token_hash = auth_service.hash_invite_token(token)

  company_invite = await _single(
    route_session, "SELECT id, company_id, email, role, status, expires_at FROM company_invitations WHERE token_hash = :h LIMIT 2", {"h": token_hash}
  )
  if company_invite is not None:
    return await _accept_company_invite(route_session, user, company_invite)

  # No company invitation for this token: the shared helper accepts byrå-team invites; this route maps its outcome
  # onto the long-standing HTTP contract.
  outcome = await accept_pending_team_invite_by_token(route_session, user.id, user.email, token)
  if outcome.status == "accepted":
    return JSONResponse({"data": {"type": "team", "teamId": outcome.team_id, "teamName": outcome.team_name}})
  if outcome.status == "already_member":
    return JSONResponse({"error": "Du är redan medlem."}, status_code=409)
  if outcome.status == "expired":
    return JSONResponse({"error": "Inbjudan har gått ut."}, status_code=410)
  if outcome.status == "wrong_email":
    return JSONResponse({"error": "E-postadressen matchar inte inbjudan."}, status_code=403)
  if outcome.status == "error":
    return JSONResponse({"error": "Kunde inte lägga till medlem."}, status_code=500)
  return JSONResponse({"error": "Inbjudan är ogiltig."}, status_code=400)


async def _accept_company_invite(session: DBSession, user: Any, invite: Any) -> Response:
  """Company-invite acceptance. The checks only this request can answer come first (still pending, not expired, the
  signed-in account is the invited address); then the invitation is claimed and the membership created, or neither."""
  if invite.status != "pending":
    return JSONResponse({"error": "Inbjudan är ogiltig."}, status_code=400)

  if invite.expires_at < datetime.now(UTC):
    # The TS ignored the update's returned error: the answer is 410 either way.
    try:
      async with session.begin_nested():
        await session.execute(text("UPDATE company_invitations SET status = 'expired' WHERE id = :id"), {"id": invite.id})
    except SQLAlchemyError:
      pass
    return JSONResponse({"error": "Inbjudan har gått ut."}, status_code=410)

  if (user.email or "").lower() != invite.email.lower() or user.email is None:
    return JSONResponse({"error": "E-postadressen matchar inte inbjudan."}, status_code=403)

  # Claim the invitation, then add the user to the company. The claim is what spends the token: the status check above
  # only reads, so two requests can both pass it, but only one can move the row out of 'pending'.
  outcome = await redeem_company_invitation(session, user.id, invite)
  # Lost claim: accepted, revoked or expired since the read. Nothing was created.
  if outcome == "gone":
    return JSONResponse({"error": "Inbjudan är ogiltig."}, status_code=400)
  # The membership already existed: the invitation is fulfilled and spent.
  if outcome == "already_member":
    return JSONResponse({"error": "Du är redan medlem."}, status_code=409)
  # The claim or the insert failed: no membership, and the invitation is pending again so the link still works.
  if outcome == "error":
    return JSONResponse({"error": "Kunde inte lägga till medlem."}, status_code=500)

  # Set the active company. Non-fatal: the membership exists and the resolver falls back to it, but logged.
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
          ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
        """),
        {"u": user.id, "c": invite.company_id},
      )
  except SQLAlchemyError as e:
    log.error("[team/accept] failed to set active company", e)  # noqa: TRY400 - console.error, as the TS logged it

  return JSONResponse({"data": {"type": "company", "companyId": str(invite.company_id)}})


# ── /team/invite ─────────────────────────────────────────────────────────────────────────────────────────────


class TeamInviteSchema(ZodModel):
  email: Annotated[ZString, trim(), AfterValidator(lambda v: v.lower()), email("Ogiltig e-postadress.")]
  # Team invitations never mint owners: the schema is the first gate, the accept path re-checks.
  role: Literal["admin", "member"] = "member"
  # Explicit team target for users in several teams, checked against the caller's own memberships.
  teamId: Annotated[ZString, uuid()] = OMIT
  # The client companies a member invite grants; omitted means every company of the team, including new ones. Owners
  # and admins always have all.
  companyIds: ChosenCompanyIds = OMIT

  @zod_refine
  def _refine(self) -> "TeamInviteSchema":
    ctx = RefineCtx()
    if "companyIds" in self.model_fields_set and self.companyIds and self.role != "member":
      ctx.add(MANAGERS_HAVE_ALL_COMPANIES_MESSAGE, ["companyIds"])
    ctx.done()
    return self


async def _memberships(session: DBSession, user_id: Any) -> list[Any]:
  """Every team membership of the user, with the team's id, name, kind and created_at (null when the team is gone).
  A failed read is no memberships, as the TS's `memberships ?? []` ignored the error."""
  try:
    async with session.begin_nested():
      return list(
        (
          await session.execute(
            text("""
              SELECT tm.team_id, tm.role, t.id AS t_id, t.name AS t_name, t.kind AS t_kind, t.created_at AS t_created_at
              FROM team_members tm LEFT JOIN teams t ON t.id = tm.team_id
              WHERE tm.user_id = :u
            """),
            {"u": user_id},
          )
        ).all()
      )
  except SQLAlchemyError:
    return []


def _by_team_created(a: Any, b: Any) -> int:
  """(a.teams?.created_at ?? '').localeCompare(b.teams?.created_at ?? ''): the ISO timestamps' order, missing first."""
  a_key = (a.t_created_at is not None, a.t_created_at or datetime.min.replace(tzinfo=UTC))
  b_key = (b.t_created_at is not None, b.t_created_at or datetime.min.replace(tzinfo=UTC))
  return (a_key > b_key) - (a_key < b_key)


def _byra_first(rows: list[Any]) -> Any | None:
  byra = sorted((m for m in rows if m.t_kind == "byra"), key=functools.cmp_to_key(_by_team_created))
  return byra[0] if byra else None


@router.post("/team/invite", summary="Invite a consultant to a byrå team", response_model=None)
async def invite_to_team(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  try:
    body = await validate_body(request, TeamInviteSchema, operation="team.invite")
  except ValidationFailed as failed:
    return failed.response
  invite_email, role = body.email, body.role
  requested_team_id = body.teamId if "teamId" in body.model_fields_set else None
  company_ids = body.companyIds if "companyIds" in body.model_fields_set else None

  rows = await _memberships(route_session, user.id)
  if requested_team_id:
    target = next((m for m in rows if str(m.team_id) == requested_team_id), None)
    if target is None:
      return JSONResponse({"error": "Team hittades inte."}, status_code=404)
  else:
    # Default: the caller's byrå team, earliest-created first.
    target = _byra_first(rows)

  # Kind gate: invitations exist for byrå teams only (exact legacy message).
  if target is None or target.t_kind != "byra":
    return JSONResponse({"error": "Teaminbjudningar är inaktiverade. Bjud in via enskilda företag."}, status_code=403)
  if target.role not in ("owner", "admin"):
    return _forbidden()
  team_id = target.team_id

  # Chosen companies must be the team's own clients.
  if company_ids:
    on_team = await filter_team_client_company_ids(route_session, team_id, company_ids)
    if len(on_team) != len(company_ids):
      return JSONResponse({"error": COMPANIES_OUTSIDE_TEAM_MESSAGE}, status_code=400)
  invited_company_ids = company_ids or None

  # Already a member? (profiles.email is lowercased like the schema output.)
  profile = await _single(route_session, "SELECT id FROM profiles WHERE email = :e LIMIT 2", {"e": invite_email})
  if profile is not None:
    existing_member = await _single(route_session, "SELECT id FROM team_members WHERE team_id = :t AND user_id = :u LIMIT 2", {"t": team_id, "u": profile.id})
    if existing_member is not None:
      return JSONResponse({"error": "Denna person är redan medlem."}, status_code=409)

  # A live pending invitation blocks; a spent or expired one is re-issued in place (unique on the pair).
  existing = await _single(
    route_session, "SELECT id, status, expires_at FROM team_invitations WHERE team_id = :t AND email = :e LIMIT 2", {"t": team_id, "e": invite_email}
  )
  if existing is not None and existing.status == "pending" and existing.expires_at > datetime.now(UTC):
    return JSONResponse({"error": "En inbjudan har redan skickats till denna e-post."}, status_code=409)

  token, token_hash = auth_service.generate_invite_token()
  expires_at = auth_service.get_invite_expiry()

  try:
    async with route_session.begin_nested():
      if existing is not None:
        invitation_id = (
          await route_session.execute(
            text("""
              UPDATE team_invitations
              SET role = :r, company_ids = CAST(:cids AS uuid[]), token_hash = :h, invited_by = :u, status = 'pending', expires_at = :x
              WHERE id = :id RETURNING id
            """),
            {"r": role, "cids": invited_company_ids, "h": token_hash, "u": user.id, "x": expires_at, "id": existing.id},
          )
        ).scalar_one()
      else:
        invitation_id = (
          await route_session.execute(
            text("""
              INSERT INTO team_invitations (team_id, email, role, company_ids, token_hash, invited_by, status, expires_at)
              VALUES (:t, :e, :r, CAST(:cids AS uuid[]), :h, :u, 'pending', :x) RETURNING id
            """),
            {"t": team_id, "e": invite_email, "r": role, "cids": invited_company_ids, "h": token_hash, "u": user.id, "x": expires_at},
          )
        ).scalar_one()
  except SQLAlchemyError:
    return JSONResponse({"error": "Kunde inte skapa inbjudan."}, status_code=500)

  # The byrå team's brand drives the sender and the link; a failed send leaves the invitation valid.
  mail = await send_invite.send_team_invite_mail(team_id=team_id, email=invite_email, inviter_email=user.email or "", token=token)
  return JSONResponse(
    {
      "data": {
        "id": str(invitation_id),
        "teamId": str(team_id),
        "email": invite_email,
        "role": role,
        "company_ids": invited_company_ids,
        "status": "pending",
        "expires_at": _js_iso(expires_at),
        "email_sent": mail.email_sent,
        # Always returned so the inviter can share the link directly.
        "inviteUrl": mail.invite_url,
      }
    }
  )


# ── /team/invite/{id} ────────────────────────────────────────────────────────────────────────────────────────


async def _load_invite_for_management(session: DBSession, invite_id: str, user_id: Any) -> Any:
  """The invitation (it exists, its team is a byrå team, the caller is that team's owner/admin), or the response."""
  invite = await _single(
    session,
    """
      SELECT ti.id, ti.team_id, ti.email, ti.role, ti.status, t.kind AS team_kind
      FROM team_invitations ti LEFT JOIN teams t ON t.id = ti.team_id
      WHERE ti.id = CAST(:id AS uuid) LIMIT 2
    """,
    {"id": invite_id},
  )
  if invite is None:
    return JSONResponse({"error": "Inbjudan hittades inte."}, status_code=404)
  # Kind gate first: personal-team invitations are frozen surface.
  if invite.team_kind != "byra":
    return JSONResponse({"error": "Teaminbjudningar är inaktiverade."}, status_code=403)
  membership = await _single(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u LIMIT 2", {"t": invite.team_id, "u": user_id})
  if membership is None or membership.role not in ("owner", "admin"):
    return _forbidden()
  return invite


@router.post("/team/invite/{id}", summary="Re-send a pending byrå-team invitation", response_model=None)
async def resend_team_invite(route_session: DBSession, route_user: RouteUser, id: str) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  invite = await _load_invite_for_management(route_session, id, user.id)
  if isinstance(invite, Response):
    return invite
  if invite.status != "pending":
    return JSONResponse({"error": "Inbjudan har redan använts."}, status_code=409)

  token, token_hash = auth_service.generate_invite_token()
  expires_at = auth_service.get_invite_expiry()
  try:
    async with route_session.begin_nested():
      await route_session.execute(
        text("UPDATE team_invitations SET token_hash = :h, invited_by = :u, expires_at = :x WHERE id = :id"),
        {"h": token_hash, "u": user.id, "x": expires_at, "id": invite.id},
      )
  except SQLAlchemyError:
    return JSONResponse({"error": "Kunde inte skicka om inbjudan."}, status_code=500)

  mail = await send_invite.send_team_invite_mail(team_id=invite.team_id, email=invite.email, inviter_email=user.email or "", token=token)
  return JSONResponse(
    {
      "data": {
        "id": str(invite.id),
        "teamId": str(invite.team_id),
        "email": invite.email,
        "role": invite.role,
        "status": "pending",
        "expires_at": _js_iso(expires_at),
        "email_sent": mail.email_sent,
        "inviteUrl": mail.invite_url,
      }
    }
  )


@router.delete("/team/invite/{id}", summary="Revoke a pending byrå-team invitation", response_model=None)
async def revoke_team_invite(route_session: DBSession, route_user: RouteUser, id: str) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  invite = await _load_invite_for_management(route_session, id, user.id)
  if isinstance(invite, Response):
    return invite
  if invite.status != "pending":
    return JSONResponse({"error": "Inbjudan har redan använts."}, status_code=409)
  # A status flip, not a delete: the (team, email) pair keeps its history and a re-invite reuses the row.
  try:
    async with route_session.begin_nested():
      await route_session.execute(text("UPDATE team_invitations SET status = 'revoked' WHERE id = :id"), {"id": invite.id})
  except SQLAlchemyError:
    return JSONResponse({"error": "Kunde inte återkalla inbjudan."}, status_code=500)
  return JSONResponse({"data": {"id": str(invite.id), "status": "revoked"}})


# ── /team/members ────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/team/members", summary="The roster of one of the caller's teams", response_model=None)
async def list_team_members(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  session = route_session
  memberships = await _memberships(session, user.id)

  if not memberships:
    # Not in any team: does the user own a company (could start a team)?
    # A failed read is no owned company (`ownsCompany: !!ownedCompany` with the error ignored).
    try:
      async with session.begin_nested():
        owned = (await session.execute(text("SELECT id FROM company_members WHERE user_id = :u AND role = 'owner' LIMIT 1"), {"u": user.id})).first()
    except SQLAlchemyError:
      owned = None
    return JSONResponse(
      {
        "data": {
          "members": [],
          "invitations": [],
          "teamName": None,
          "teamId": None,
          "teamKind": None,
          "isOwner": False,
          "hasTeam": False,
          "canInvite": False,
          "teams": [],
          "ownsCompany": owned is not None,
        }
      }
    )

  requested_team_id = request.query_params.get("teamId")
  if requested_team_id:
    mine = next((m for m in memberships if str(m.team_id) == requested_team_id), None)
    if mine is None:
      return JSONResponse({"error": "Team hittades inte."}, status_code=404)
  else:
    # Default: the byrå team (the roster a consultant cares about), else the personal team; earliest-created first.
    mine = _byra_first(memberships) or sorted(memberships, key=functools.cmp_to_key(_by_team_created))[0]

  team_id = mine.team_id
  team_kind = mine.t_kind or "personal"
  is_owner = mine.role == "owner"
  can_invite = team_kind == "byra" and mine.role in ("owner", "admin")

  team_name = mine.t_name
  if not team_name:
    # A failed read is null, as the TS's ignored error was.
    try:
      async with session.begin_nested():
        team_name = (await session.execute(text("SELECT name FROM teams WHERE id = :t"), {"t": team_id})).scalar_one_or_none()
    except SQLAlchemyError:
      team_name = None

  try:
    async with session.begin_nested():
      members = (
        await session.execute(
          text("SELECT id, team_id, user_id, role, joined_at, all_companies FROM team_members WHERE team_id = :t ORDER BY joined_at ASC"), {"t": team_id}
        )
      ).all()
  except SQLAlchemyError:
    return JSONResponse({"error": "Kunde inte hämta teammedlemmar."}, status_code=500)

  user_ids = [m.user_id for m in members]
  emails: dict[Any, str | None] = {}
  if user_ids:
    # A failed profiles read leaves every email empty, as the TS's ignored error did.
    try:
      async with session.begin_nested():
        profiles = (
          await session.execute(text("SELECT id, email FROM profiles WHERE id IN :ids").bindparams(bindparam("ids", expanding=True)), {"ids": user_ids})
        ).all()
      emails = {p.id: p.email for p in profiles}
    except SQLAlchemyError:
      emails = {}

  # Pending invitations: only on byrå teams for callers who may manage them; everyone else gets [].
  invitations: list[dict[str, Any]] = []
  if can_invite:
    # A failed read is [] (`inviteRows ?? []` over the TS's ignored error), never a failed request.
    try:
      async with session.begin_nested():
        invite_rows = (
          await session.execute(
            text("""
              SELECT id, email, role, status, created_at, expires_at, company_ids FROM team_invitations
              WHERE team_id = :t AND status = 'pending' ORDER BY created_at ASC
            """),
            {"t": team_id},
          )
        ).all()
    except SQLAlchemyError:
      invite_rows = []
    invitations = [
      {
        "id": str(i.id),
        "email": i.email,
        "role": i.role,
        "status": i.status,
        "created_at": _db_iso(i.created_at),
        "expires_at": _db_iso(i.expires_at),
        "company_ids": [str(c) for c in i.company_ids] if i.company_ids is not None else None,
      }
      for i in invite_rows
    ]

  # Which client companies each member reaches, for the managers who choose it: the team's clients, and for every
  # member limited to chosen companies the ones they have. A membership added directly on a company (source='direct')
  # is listed apart: the team choice cannot remove it. A failed read fails the request, as fetchAllRows threw.
  companies: list[dict[str, Any]] = []
  reach: dict[Any, dict[str, list[str]]] = {}
  if can_invite:
    company_rows = (
      await session.execute(
        text("SELECT id, name FROM companies WHERE team_id = :t AND archived_at IS NULL ORDER BY name ASC, id ASC"),
        {"t": team_id},
      )
    ).all()
    companies = [{"id": str(c.id), "name": c.name} for c in company_rows]
    limited_user_ids = [m.user_id for m in members if m.all_companies is False]
    if limited_user_ids and companies:
      team_company_ids = {c["id"] for c in companies}
      reach_rows = (
        await session.execute(
          text("SELECT company_id, user_id, source FROM company_members WHERE user_id IN :ids ORDER BY id ASC").bindparams(bindparam("ids", expanding=True)),
          {"ids": limited_user_ids},
        )
      ).all()
      for row in reach_rows:
        company_id = str(row.company_id)
        if company_id not in team_company_ids:
          continue
        entry = reach.setdefault(row.user_id, {"team": [], "direct": []})
        (entry["direct"] if row.source == "direct" else entry["team"]).append(company_id)

  return JSONResponse(
    {
      "data": {
        "members": [
          {
            "id": str(m.id),
            "user_id": str(m.user_id),
            "email": emails.get(m.user_id) or "",
            "role": m.role,
            "joined_at": _db_iso(m.joined_at),
            "is_current_user": m.user_id == user.id,
            "all_companies": m.all_companies is not False,
            "company_ids": reach.get(m.user_id, {}).get("team", []),
            "direct_company_ids": reach.get(m.user_id, {}).get("direct", []),
          }
          for m in members
        ],
        "invitations": invitations,
        # The team's client companies, for the access choice (managers only).
        "companies": companies,
        "teamName": team_name,
        "teamId": str(team_id),
        "teamKind": team_kind,
        "isOwner": is_owner,
        "hasTeam": True,
        "canInvite": can_invite,
        # Every team of the caller, for the team switcher.
        "teams": [{"id": str(m.team_id), "name": m.t_name, "kind": m.t_kind or "personal", "role": m.role} for m in memberships],
      }
    }
  )


# ── /team/members/{id} ───────────────────────────────────────────────────────────────────────────────────────


class TeamRoleSchema(ZodModel):
  role: Literal["owner", "admin", "member"]


class TeamCompaniesSchema(ZodModel):
  """Which client companies a member reaches: null for every company of the team (including new ones), else exactly
  the chosen ones."""

  companyIds: ChosenCompanyIds | None


def _parse_patch_body(raw: Any) -> TeamRoleSchema | TeamCompaniesSchema:
  """z.union([RoleSchema, CompaniesSchema]): the first branch that parses; when neither does, the union's 400."""
  for branch in (TeamRoleSchema, TeamCompaniesSchema):
    try:
      return parse(branch, raw)
    except ZodValidationError:
      continue
  return validate_json(raw, TeamRoleSchema | TeamCompaniesSchema, operation="team_members.update_role")


async def _update_company_access(session: DBSession, target: Any, company_ids: list[str] | None) -> Response:
  """Body `{ companyIds }`: limit a member to chosen client companies, or give them every company again with null.
  Owners and admins always have every company, so only a member row can be limited. The write is
  set_team_member_companies, which moves only team-sourced company_members rows."""
  if company_ids is not None:
    if target.role != "member":
      return JSONResponse({"error": MANAGERS_HAVE_ALL_COMPANIES_MESSAGE}, status_code=400)
    on_team = await filter_team_client_company_ids(session, target.team_id, company_ids)
    if len(on_team) != len(company_ids):
      return JSONResponse({"error": COMPANIES_OUTSIDE_TEAM_MESSAGE}, status_code=400)
  try:
    async with session.begin_nested():
      await set_team_member_companies(session, target.id, company_ids)
  except Exception:
    return JSONResponse({"error": "Kunde inte ändra tillgången."}, status_code=500)
  return JSONResponse(
    {
      "data": {
        "id": str(target.id),
        "user_id": str(target.user_id),
        "team_id": str(target.team_id),
        "all_companies": company_ids is None,
        "company_ids": company_ids if company_ids is not None else [],
      }
    }
  )


async def _resolve_target_and_caller(session: DBSession, member_id: str, caller_id: Any) -> Any:
  """(target row, caller's team role), or the response: 404 for a missing row, the legacy 403 for a personal team,
  403 when the caller is not the team's owner/admin."""
  target = await _single(
    session,
    """
      SELECT tm.id, tm.team_id, tm.user_id, tm.role, t.kind AS team_kind
      FROM team_members tm LEFT JOIN teams t ON t.id = tm.team_id
      WHERE tm.id = CAST(:id AS uuid) LIMIT 2
    """,
    {"id": member_id},
  )
  if target is None:
    return JSONResponse({"error": "Medlem hittades inte."}, status_code=404)
  if target.team_kind != "byra":
    return JSONResponse({"error": "Team har bara en ägare och kan inte ändras."}, status_code=403)
  membership = await _single(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u LIMIT 2", {"t": target.team_id, "u": caller_id})
  caller_role = membership.role if membership is not None else None
  if caller_role not in ("owner", "admin"):
    return _forbidden()
  return target, caller_role


async def _count_team_owners(session: DBSession, team_id: Any) -> int:
  """countTeamOwners: `count ?? 0`, so a failed read counts no owners (and the last-owner guard answers 409)."""
  try:
    async with session.begin_nested():
      return (await session.execute(text("SELECT count(*) FROM team_members WHERE team_id = :t AND role = 'owner'"), {"t": team_id})).scalar_one()
  except SQLAlchemyError:
    return 0


def _member_data(target: Any, role: str) -> dict[str, Any]:
  return {"id": str(target.id), "user_id": str(target.user_id), "team_id": str(target.team_id), "role": role}


@router.patch("/team/members/{id}", summary="Change a byrå team member's role", response_model=None)
@with_route_context("team_members.update_role")
async def update_team_member_role(request: Request, ctx: RouteContext, id: str) -> Response:
  """Change a byrå team member's role, or, with `{ companyIds }`, which client companies they reach."""
  try:
    raw = json_parse(await request.body())
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Invalid JSON in request body", "type": "validation_error"}, status_code=400)
  try:
    body = _parse_patch_body(raw)
  except ValidationFailed as failed:
    return failed.response
  session = ctx.session
  resolved = await _resolve_target_and_caller(session, id, ctx.user.id)
  if isinstance(resolved, Response):
    return resolved
  target, caller_role = resolved

  if isinstance(body, TeamCompaniesSchema):
    return await _update_company_access(session, target, body.companyIds)
  new_role = body.role

  if new_role == "owner" and caller_role != "owner":
    return JSONResponse({"error": "Endast en ägare kan utse en annan ägare."}, status_code=403)
  if target.role == "owner" and caller_role != "owner":
    return JSONResponse({"error": "Endast en ägare kan ändra en ägares roll."}, status_code=403)
  if target.role == "owner" and new_role != "owner" and await _count_team_owners(session, target.team_id) <= 1:
    return JSONResponse({"error": "Teamet måste ha minst en ägare."}, status_code=409)

  if target.role == new_role:
    # No-op: skip the write and the re-sync cascade it would fire.
    return JSONResponse({"data": _member_data(target, new_role)})

  # Only team_members.role: the team_member_sync_role_update trigger re-syncs the client companies.
  try:
    async with session.begin_nested():
      await session.execute(text("UPDATE team_members SET role = :r WHERE id = :id"), {"r": new_role, "id": target.id})
  except SQLAlchemyError:
    return JSONResponse({"error": "Kunde inte ändra rollen."}, status_code=500)
  return JSONResponse({"data": _member_data(target, new_role)})


@router.delete("/team/members/{id}", summary="Remove a member from a byrå team", response_model=None)
@with_route_context("team_members.remove")
async def remove_team_member(ctx: RouteContext, id: str) -> Response:
  session = ctx.session
  resolved = await _resolve_target_and_caller(session, id, ctx.user.id)
  if isinstance(resolved, Response):
    return resolved
  target, caller_role = resolved

  if target.role == "owner":
    # Owners are only removed by owners; the last owner is never removed.
    if caller_role != "owner":
      return JSONResponse({"error": "Endast en ägare kan ta bort en ägare."}, status_code=403)
    if await _count_team_owners(session, target.team_id) <= 1:
      return JSONResponse({"error": "Teamet måste ha minst en ägare."}, status_code=409)

  # Only the team_members row: the team_member_sync_delete trigger removes the team-sourced company memberships.
  try:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM team_members WHERE id = :id"), {"id": target.id})
  except SQLAlchemyError:
    return JSONResponse({"error": "Kunde inte ta bort medlemmen."}, status_code=500)
  return JSONResponse({"data": {"id": str(target.id), "removed": True}})
