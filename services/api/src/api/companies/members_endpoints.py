# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""Company member and invitation routes (ports of src/app/api/company/members/**/route.ts, tenancy.api.01):

  GET    /company/members              members and pending invitations of the active company
  PATCH  /company/members/{id}         change a member's role (owner only; never the owner, yourself or a team member)
  DELETE /company/members/{id}         remove a member (owner/admin; never the owner, yourself or a team member)
  POST   /company/members/invite       invite someone (owner/admin; blocked while the multi-user seat is frozen)
  POST   /company/members/invite/{id}  re-send a pending invitation with a fresh token
  PATCH  /company/members/invite/{id}  change the role a pending invitation grants
  DELETE /company/members/invite/{id}  revoke a pending invitation

Other members' emails are not readable through the caller's own rows, so these read across the company as
Accounted's service client did; every query still filters by the active company.
"""

import re
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import AfterValidator
from sqlalchemy import bindparam, text
from starlette.responses import Response

from api.agent.service import COMPANY_ADMIN_ROLES
from api.auth import service as auth_service
from api.bookkeeping.engine import is_uuid
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.public_flags import flag_enabled
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZodModel, ZString, email, trim
from api.companies import client_profile, entitlements, trusted_origin
from api.companies.entitlement_keys import CAPABILITY
from api.companies.member_roles import CompanyRoleChangeSchema, GrantableCompanyRole
from api.companies.profiles import ProfileId
from api.companies.router import router
from api.mail import service as mail_service
from api.mailer import send_invite
from api.settings import settings


def _js_iso(value: datetime) -> str:
  return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _iso_or_none(value: datetime | None) -> str | None:
  """A timestamp read from the database, as PostgREST's JSON carried it."""
  return value.isoformat() if value is not None else None


async def _caller_role(ctx: RouteContext) -> str | None:
  return (
    await ctx.session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": ctx.company_id, "u": ctx.user.id})
  ).scalar_one_or_none()


def _forbidden() -> JSONResponse:
  return JSONResponse({"error": "Behörighet saknas."}, status_code=403)


def _malformed_id(ctx: RouteContext, param: str) -> JSONResponse | None:
  """withRouteContext's uuidParams: a path id that is not a uuid answers NOT_FOUND before the handler reads anything."""
  if is_uuid(param):
    return None
  return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="path parameter id is not a uuid")


def _seat_frozen() -> JSONResponse:
  """Same envelope as capabilityBlockedResponse, so the UI upsells consistently."""
  return JSONResponse(
    {
      "error": "Bjud in fler personer med betald plan.",
      "error_en": "Invite more people with a paid plan.",
      "capability_blocked": True,
      "capability": CAPABILITY.multi_user,
    },
    status_code=403,
  )


# ── GET /company/members ─────────────────────────────────────────────────────────────────────────────────────


@router.get("/company/members", summary="Members and pending invitations of the active company", response_model=None)
@with_route_context("company_members.list")
async def list_members(ctx: RouteContext) -> Response:
  session = ctx.session
  members = (
    await session.execute(
      text("SELECT id, user_id, role, source, joined_at FROM company_members WHERE company_id = :c ORDER BY joined_at ASC"), {"c": ctx.company_id}
    )
  ).all()
  # Emails and names from profiles: the name is what attribution lines read ("Claude åt Jonas Ek", lib/attribution).
  user_ids = [m.user_id for m in members]
  emails: dict[Any, str | None] = {}
  names: dict[Any, str | None] = {}
  if user_ids:
    rows = (
      await session.execute(text("SELECT id, email, full_name FROM profiles WHERE id IN :ids").bindparams(bindparam("ids", expanding=True)), {"ids": user_ids})
    ).all()
    emails = {r.id: r.email for r in rows}
    names = {r.id: (r.full_name or "").strip() or None for r in rows}
  invitations = (
    await session.execute(
      text("""
        SELECT id, email, role, status, expires_at, created_at FROM company_invitations
        WHERE company_id = :c AND status = 'pending' ORDER BY created_at DESC
      """),
      {"c": ctx.company_id},
    )
  ).all()

  current = next((m for m in members if m.user_id == ctx.user.id), None)
  can_invite = current is not None and current.role in ("owner", "admin")
  # Multi-user seat gate: while frozen the invite POST answers 403, so the UI shows the upsell instead.
  access = await entitlements.get_multi_user_state(session, ctx.company_id) if can_invite else None
  # The byrå's profile choice: present only when the company is a client on the caller's byrå team. The invite form
  # then requires a profile for the client; everyone else's form is unchanged.
  profile_choice = await client_profile.read_client_profile_choice(session, ctx.company_id, ctx.user.id) if can_invite else None

  return JSONResponse(
    jsonable_encoder(
      {
        "data": {
          "members": [
            {
              "id": str(m.id),
              "user_id": str(m.user_id),
              "email": emails.get(m.user_id) or "",
              "full_name": names.get(m.user_id),
              "role": m.role,
              "source": m.source,
              "joined_at": _iso_or_none(m.joined_at),
              "is_current_user": m.user_id == ctx.user.id,
            }
            for m in members
          ],
          "invitations": [
            {
              "id": str(i.id),
              "email": i.email,
              "role": i.role,
              "status": i.status,
              "expires_at": _iso_or_none(i.expires_at),
              "created_at": _iso_or_none(i.created_at),
            }
            for i in invitations
          ],
          "canInvite": can_invite,
          "inviteRequiresUpgrade": access is not None and access.state == "frozen",
          "profileChoice": profile_choice.to_json() if profile_choice else None,
        }
      }
    )
  )


# ── /company/members/{id} ────────────────────────────────────────────────────────────────────────────────────


async def _load_member_for_management(ctx: RouteContext, member_id: str, caller_roles: tuple[str, ...] = ("owner", "admin")) -> Any | JSONResponse:
  """Shared gate chain for acting on one member of the active company (remove and role change): the caller must hold
  one of `caller_roles` in the company (owner or admin to remove, owner to change a role), and the member must belong
  to it. The role gate runs first, so a caller without the right cannot probe which member ids exist.

  Accounted's second read without the source column (for a database before that migration) has no counterpart: the
  column always exists here, so a member is never read with an unknown source."""
  if await _caller_role(ctx) not in caller_roles:
    return _forbidden()
  member = None
  async with ctx.session.begin_nested():
    try:
      member = (
        await ctx.session.execute(
          text("SELECT id, user_id, role, source FROM company_members WHERE id = CAST(:id AS uuid) AND company_id = :c"),
          {"id": member_id, "c": ctx.company_id},
        )
      ).one_or_none()
    except Exception:
      member = None
  if member is None:
    return JSONResponse({"error": "Medlem hittades inte."}, status_code=404)
  return member


@router.patch("/company/members/{id}", summary="Change the role of a member of the active company", response_model=None)
@with_route_context("company_members.update_role", require_write=True)
async def update_member_role(request: Request, ctx: RouteContext, id: str) -> Response:
  """Change a member's role to one an invitation can grant (api.companies.member_roles). Only the company's owner may
  change a role, the rule the trigger enforce_company_member_role_transitions holds for a user's own session; the
  route holds it itself. Refused: a role outside the grantable ones (400), the caller's own row (400), the owner's row
  (400), a team-sourced row (400: its role follows the team role), and demoting the last owner or admin (409)."""
  if (malformed := _malformed_id(ctx, id)) is not None:
    return malformed
  try:
    body = await validate_body(request, CompanyRoleChangeSchema, log=ctx.log, operation="company_members.update_role")
  except ValidationFailed as failed:
    return failed.response
  new_role = body.role

  loaded = await _load_member_for_management(ctx, id, ("owner",))
  if isinstance(loaded, Response):
    return loaded
  member = loaded

  if member.user_id == ctx.user.id:
    return JSONResponse({"error": "Du kan inte ändra din egen roll."}, status_code=400)
  if member.role == "owner":
    return JSONResponse({"error": "Ägarens roll kan inte ändras här."}, status_code=400)
  if member.source == "team":
    return JSONResponse({"error": "Denna medlem läggs till via teamet. Ändra rollen i teamet istället."}, status_code=400)

  result = {"data": {"id": str(member.id), "user_id": str(member.user_id), "role": new_role}}
  # No-op: nothing to write.
  if member.role == new_role:
    return JSONResponse(result)

  # An admin leaving the admin role: someone must still manage the company.
  if member.role == "admin":
    try:
      async with ctx.session.begin_nested():
        count = (
          await ctx.session.execute(
            text("SELECT count(*) FROM company_members WHERE company_id = :c AND role IN :roles").bindparams(bindparam("roles", expanding=True)),
            {"c": ctx.company_id, "roles": list(COMPANY_ADMIN_ROLES)},
          )
        ).scalar_one()
    except Exception:
      return JSONResponse({"error": "Kunde inte ändra rollen."}, status_code=500)
    if count <= 1:
      return JSONResponse({"error": "Företaget måste ha minst en ägare eller administratör."}, status_code=409)

  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("UPDATE company_members SET role = :r WHERE id = :id AND company_id = :c"), {"r": new_role, "id": member.id, "c": ctx.company_id}
      )
  except Exception:
    return JSONResponse({"error": "Kunde inte ändra rollen."}, status_code=500)

  ctx.log.info("company member role changed", memberId=str(member.id), fromRole=member.role, toRole=new_role)
  return JSONResponse(result)


@router.delete("/company/members/{id}", summary="Remove a member from the active company", response_model=None)
@with_route_context("company_members.remove", require_write=True)
async def remove_member(ctx: RouteContext, id: str) -> Response:
  session = ctx.session
  loaded = await _load_member_for_management(ctx, id)
  if isinstance(loaded, Response):
    return loaded
  member = loaded
  if member.user_id == ctx.user.id:
    return JSONResponse({"error": "Du kan inte ta bort dig själv."}, status_code=400)
  if member.role == "owner":
    return JSONResponse({"error": "Ägaren kan inte tas bort."}, status_code=400)
  if member.source == "team":
    return JSONResponse({"error": "Denna medlem läggs till via teamet. Ta bort från teamet istället."}, status_code=400)

  try:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM company_members WHERE id = :id AND company_id = :c"), {"id": member.id, "c": ctx.company_id})
  except Exception:
    return JSONResponse({"error": "Kunde inte ta bort medlem."}, status_code=500)
  return JSONResponse({"data": {"removed": id}})


# ── POST /company/members/invite ─────────────────────────────────────────────────────────────────────────────


class InviteSchema(ZodModel):
  email: Annotated[ZString, trim(), AfterValidator(lambda v: v.lower()), email("Ogiltig e-postadress.")]
  role: GrantableCompanyRole = "viewer"
  # The client's profile (api.companies.profiles): required when the caller is the byrå of this client company,
  # refused from anyone else.
  profile_id: ProfileId = OMIT


def mask_email(value: str) -> str:
  """First local-part character + *** + domain, e.g. "j***@example.com": keeps invitee PII out of the log."""
  at = value.find("@")
  if at <= 0:
    return "***"
  return f"{value[0]}***{value[at:]}"


_ALREADY_REGISTERED = re.compile(r"already been registered", re.IGNORECASE)


@router.post("/company/members/invite", summary="Invite someone to the active company", response_model=None)
@with_route_context("company_members.invite", require_write=True)
async def invite_member(request: Request, ctx: RouteContext) -> Response:
  session = ctx.session
  # Owner/admin: stricter than the write gate.
  if await _caller_role(ctx) not in ("owner", "admin"):
    return _forbidden()

  # A company in its post-lapse grace window may still invite; only the frozen state blocks.
  access = await entitlements.get_multi_user_state(session, ctx.company_id)
  if access.state == "frozen":
    return _seat_frozen()

  try:
    body = await validate_body(request, InviteSchema, log=ctx.log, operation="company_members.invite")
  except ValidationFailed as failed:
    return failed.response
  invite_email, role = body.email, body.role
  profile_id: ProfileId | None = body.profile_id if "profile_id" in body.model_fields_set else None

  # Profiles and Suggestions: a byrå inviting into its client company picks the client's profile; nobody else may set
  # one through an invite.
  profile_choice = await client_profile.read_client_profile_choice(session, ctx.company_id, ctx.user.id)
  if profile_choice is not None and not profile_id:
    return JSONResponse({"error": "Välj vilken profil kunden ska starta med."}, status_code=400)
  if profile_choice is None and profile_id:
    return JSONResponse({"error": "Bara kundens byrå kan välja profil."}, status_code=403)

  already_member = (
    await session.execute(
      text("""
        SELECT EXISTS (
          SELECT 1 FROM company_members cm JOIN profiles p ON p.id = cm.user_id
          WHERE cm.company_id = :c AND lower(p.email) = :e
        )
      """),
      {"c": ctx.company_id, "e": invite_email},
    )
  ).scalar_one()
  if already_member:
    return JSONResponse({"error": "Denna person är redan medlem."}, status_code=409)

  # An existing invitation that is still pending AND still valid blocks a second send. A pending one whose link has
  # run out does not: inviting the same address again is the natural next step, so it falls through to the update
  # below, which issues a fresh link in place like the re-send button does.
  existing = (
    await session.execute(
      text("SELECT id, status, expires_at FROM company_invitations WHERE company_id = :c AND email = :e LIMIT 2"),
      {"c": ctx.company_id, "e": invite_email},
    )
  ).all()
  # .single(): anything but exactly one row reads as none.
  existing_invite = existing[0] if len(existing) == 1 else None
  existing_still_valid = (
    existing_invite is not None
    and existing_invite.status == "pending"
    and existing_invite.expires_at is not None
    and existing_invite.expires_at > datetime.now(UTC)
  )
  if existing_still_valid:
    return JSONResponse({"error": "En inbjudan har redan skickats till denna e-post."}, status_code=409)

  company_name = (await session.execute(text("SELECT name FROM companies WHERE id = :c"), {"c": ctx.company_id})).scalar_one_or_none()

  token, token_hash = auth_service.generate_invite_token()
  expires_at = auth_service.get_invite_expiry()

  # The request host is used only when it is the canonical app host or a registered brand domain.
  app_origin = await trusted_origin.resolve_request_app_origin(request, session=session)

  # A deployment with public signup off (FORTKNOX_AUTH_SIGNUPS_DISABLED=true) provisions the invitee's account
  # first, so an invitee without one does not dead-end on a refused signup. Hosted leaves the flag unset.
  user_provisioned = False
  if flag_enabled(settings.AUTH_SIGNUPS_DISABLED):
    email_exists = False
    try:
      email_exists = await mail_service.check_email_exists(session, invite_email)
    except Exception as e:
      # The auth provider is the authority: attempt provisioning anyway.
      ctx.log.warning("check_email_exists failed; attempting provisioning anyway", message=str(e))
    if not email_exists:
      provision_error = await auth_service.provision_invited_user(invite_email, f"{app_origin}/invite/{token}")
      if provision_error is not None:
        already = provision_error.code == "email_exists" or _ALREADY_REGISTERED.search(provision_error.message) is not None
        if not already:
          ctx.log.error("invitee auth provisioning failed", error=provision_error.message, to=mask_email(invite_email))
          # As GoTrue's AuthApiError: an Error carrying the code.
          error = Exception(provision_error.message)
          error.code = provision_error.code  # type: ignore[attr-defined]
          return JSONResponse({"error": get_error_message(error, context="auth", status_code=502)}, status_code=502)
      else:
        user_provisioned = True

  # The byrå's profile pick, stored before the invitation exists so the invite page shows what the byrå prepared.
  # Unchanged picks write nothing.
  if profile_choice is not None and profile_id and profile_id != profile_choice.current:
    profile_error = await client_profile.store_client_profile(session, ctx.company_id, profile_id)
    if profile_error is not None:
      ctx.log.error("client profile write failed", error=str(profile_error))
      return JSONResponse({"error": "Kunde inte spara kundens profil."}, status_code=500)

  try:
    async with session.begin_nested():
      if existing_invite is not None:
        await session.execute(
          text("""
            UPDATE company_invitations SET token_hash = :h, invited_by = :u, status = 'pending', expires_at = :x, role = :r WHERE id = :id
          """),
          {"h": token_hash, "u": ctx.user.id, "x": expires_at, "r": role, "id": existing_invite.id},
        )
      else:
        await session.execute(
          text("""
            INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, status, expires_at)
            VALUES (:c, :e, :r, :h, :u, 'pending', :x)
          """),
          {"c": ctx.company_id, "e": invite_email, "r": role, "h": token_hash, "u": ctx.user.id, "x": expires_at},
        )
  except Exception:
    return JSONResponse({"error": "Kunde inte skapa inbjudan."}, status_code=500)

  mail = await send_invite.send_company_invite_mail(
    company_id=ctx.company_id,
    company_name=company_name,
    email=invite_email,
    inviter_email=ctx.user.email or "",
    token=token,
    app_origin=app_origin,
    log=ctx.log,
  )
  return JSONResponse(
    {
      "data": {
        "email": invite_email,
        "status": "pending",
        "email_sent": mail.email_sent,
        "user_provisioned": user_provisioned,
        # Always returned so the inviter can share the link directly.
        "inviteUrl": mail.invite_url,
      }
    }
  )


# ── /company/members/invite/{id} ─────────────────────────────────────────────────────────────────────────────


async def _load_invite_for_management(ctx: RouteContext, invite_id: str) -> Any | JSONResponse:
  """Shared gate chain for revoke, re-send and role change. The role gate first (so a caller without the right
  cannot probe which invitation ids exist), then the invitation of the active company."""
  if await _caller_role(ctx) not in ("owner", "admin"):
    return _forbidden()
  invitation = None
  async with ctx.session.begin_nested():
    try:
      invitation = (
        await ctx.session.execute(
          text("SELECT id, company_id, email, role, status FROM company_invitations WHERE id = CAST(:id AS uuid) AND company_id = :c"),
          {"id": invite_id, "c": ctx.company_id},
        )
      ).one_or_none()
    except Exception:
      invitation = None
  if invitation is None:
    return JSONResponse({"error": "Inbjudan hittades inte."}, status_code=404)
  return invitation


@router.post("/company/members/invite/{id}", summary="Re-send a pending invitation", response_model=None)
@with_route_context("company_members.resend_invite", require_write=True)
async def resend_invite(request: Request, ctx: RouteContext, id: str) -> Response:
  session = ctx.session
  loaded = await _load_invite_for_management(ctx, id)
  if isinstance(loaded, Response):
    return loaded
  invitation = loaded

  if invitation.status != "pending":
    return JSONResponse({"error": "Inbjudan är inte längre aktiv."}, status_code=409)

  # Reviving an invitation is inviting again: refused in the same frozen state as the invite route.
  access = await entitlements.get_multi_user_state(session, ctx.company_id)
  if access.state == "frozen":
    return _seat_frozen()

  company_name = (await session.execute(text("SELECT name FROM companies WHERE id = :c"), {"c": ctx.company_id})).scalar_one_or_none()

  # Resolved before the token is rotated: a failed brand lookup must not kill the link the invitee already holds.
  app_origin = await trusted_origin.resolve_request_app_origin(request, session=session)

  token, token_hash = auth_service.generate_invite_token()
  expires_at = auth_service.get_invite_expiry()

  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE company_invitations SET token_hash = :h, invited_by = :u, expires_at = :x WHERE id = :id AND company_id = :c"),
        {"h": token_hash, "u": ctx.user.id, "x": expires_at, "id": invitation.id, "c": ctx.company_id},
      )
  except Exception:
    return JSONResponse({"error": "Kunde inte skicka om inbjudan."}, status_code=500)

  mail = await send_invite.send_company_invite_mail(
    company_id=ctx.company_id,
    company_name=company_name,
    email=invitation.email,
    inviter_email=ctx.user.email or "",
    token=token,
    app_origin=app_origin,
    log=ctx.log,
  )
  return JSONResponse(
    {
      "data": {
        "id": str(invitation.id),
        "email": invitation.email,
        "role": invitation.role,
        "status": "pending",
        "expires_at": _js_iso(expires_at),
        "email_sent": mail.email_sent,
        "inviteUrl": mail.invite_url,
      }
    }
  )


@router.patch("/company/members/invite/{id}", summary="Change the role a pending invitation grants", response_model=None)
@with_route_context("company_members.update_invite_role", require_write=True)
async def update_invite_role(request: Request, ctx: RouteContext, id: str) -> Response:
  """Change the role a pending invitation grants, to one the invite form offers (never owner, which the invitation
  trigger enforce_company_invitation_role refuses too). Same gates as POST and DELETE. The link stays as it is: the
  role is read when the invitation is accepted, so nothing is mailed again and no seat is added. The write is
  conditional on the invitation still being pending: one accepted or revoked in the meantime answers 409."""
  if (malformed := _malformed_id(ctx, id)) is not None:
    return malformed
  try:
    body = await validate_body(request, CompanyRoleChangeSchema, log=ctx.log, operation="company_members.update_invite_role")
  except ValidationFailed as failed:
    return failed.response
  new_role = body.role

  loaded = await _load_invite_for_management(ctx, id)
  if isinstance(loaded, Response):
    return loaded
  invitation = loaded

  def inactive() -> JSONResponse:
    return JSONResponse({"error": "Inbjudan är inte längre aktiv."}, status_code=409)

  if invitation.status != "pending":
    return inactive()

  result = {"data": {"id": str(invitation.id), "email": invitation.email, "role": new_role, "status": "pending"}}
  if invitation.role == new_role:
    return JSONResponse(result)

  try:
    async with ctx.session.begin_nested():
      updated = (
        await ctx.session.execute(
          text("UPDATE company_invitations SET role = :r WHERE id = :id AND company_id = :c AND status = 'pending' RETURNING id"),
          {"r": new_role, "id": invitation.id, "c": ctx.company_id},
        )
      ).all()
  except Exception:
    return JSONResponse({"error": "Kunde inte ändra rollen."}, status_code=500)
  if not updated:
    return inactive()

  ctx.log.info("company invitation role changed", invitationId=str(invitation.id), fromRole=invitation.role, toRole=new_role)
  return JSONResponse(result)


@router.delete("/company/members/invite/{id}", summary="Revoke a pending invitation", response_model=None)
@with_route_context("company_members.revoke_invite", require_write=True)
async def revoke_invite(ctx: RouteContext, id: str) -> Response:
  loaded = await _load_invite_for_management(ctx, id)
  if isinstance(loaded, Response):
    return loaded
  if loaded.status != "pending":
    return JSONResponse({"error": "Inbjudan är inte väntande."}, status_code=400)
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("UPDATE company_invitations SET status = 'revoked' WHERE id = :id AND company_id = :c"), {"id": loaded.id, "c": ctx.company_id}
      )
  except Exception:
    return JSONResponse({"error": "Kunde inte återkalla inbjudan."}, status_code=500)
  return JSONResponse({"data": {"revoked": id}})
