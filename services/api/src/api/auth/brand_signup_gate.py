"""Invite-only signup gate for white-label brand domains (port of src/lib/auth/brand-signup-gate.ts, ported early by
auth.api.01 from auth.api.02).

A brand domain belongs to the partner's people: when a brand has signup_mode = 'invite_only', creating an account on
that domain requires a brand_signup_allowlist entry for the email or a valid pending company or byrå-team invite for
it. Enforced
server-side where an account would be created (POST /auth/signup; BankID signup; for Google sign-ins the dashboard
bounce below). Fail-CLOSED on the allowlist and invite lookups: on a transient query error a gated brand refuses.

The visitor is anonymous at signup, so the reads run on the caller's session without a company context (Accounted's
cookieless service client). Brand resolution by host is tenancy's (api.companies.service).
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import unquote

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.invite_tokens import hash_invite_token
from api.common.whatwg_url import url_hostname
from api.companies import service as companies_service
from api.companies.service import Brand

log = structlog.get_logger("brand-signup-gate")

# The pre-auth invite cookie the invite page sets (consume-invite-cookie.ts INVITE_COOKIE_NAME).
INVITE_COOKIE_NAME = "gnubok-invite-token"

type GateVia = Literal["no_brand", "open", "allowlist", "invite"]


@dataclass(frozen=True, slots=True)
class BrandSignupGateResult:
  """allowed with `via`; refused with the brand; or refused with lookup_failed (the brands lookup itself failed: the
  caller must fail safe, 503, never treat it as an unbranded host)."""

  allowed: bool
  brand: Brand | None
  via: GateVia | None = None
  lookup_failed: bool = False


async def is_email_on_brand_allowlist(session: AsyncSession, brand_id: str, email: str) -> bool:
  """Whether `email` is on the brand's signup allowlist (case-insensitive). A query error reads as "not
  allowlisted"."""
  normalized = email.strip().lower()
  if not normalized:
    return False
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT id FROM brand_signup_allowlist WHERE brand_id = :b AND email = :e LIMIT 1"),
          {"b": brand_id, "e": normalized},
        )
      ).one_or_none()
  except Exception as e:
    log.error("allowlist lookup failed; treating as not allowlisted", brandId=brand_id, message=str(e))  # noqa: TRY400 - the TS log.error, no traceback
    return False
  return row is not None


def _is_live_invite_for(row: Any, email: str) -> bool:
  return row.status == "pending" and row.expires_at > datetime.now(UTC) and row.email.lower() == email.strip().lower()


async def _is_valid_invite_for_email(session: AsyncSession, invite_token: str, email: str) -> bool:
  """Whether `invite_token` is a live invite for `email`: pending, unexpired, same address. Either kind counts, a
  company invite or a byrå-team invite (the two tables /team/accept redeems from), with the byrå-only kind gate on
  team invites. Fail-closed: a query error on either table reads as invalid, and a company-invite error never falls
  through to the team invites."""
  token_hash = hash_invite_token(invite_token)
  try:
    async with session.begin_nested():
      company_invite = (
        await session.execute(text("SELECT email, status, expires_at FROM company_invitations WHERE token_hash = :h"), {"h": token_hash})
      ).one_or_none()
  except Exception as e:
    log.error("invite lookup failed; treating as invalid", message=str(e))  # noqa: TRY400 - the TS log.error, no traceback
    return False
  if company_invite is not None:
    return _is_live_invite_for(company_invite, email)

  try:
    async with session.begin_nested():
      team_invite = (
        await session.execute(
          text("""
            SELECT ti.email, ti.status, ti.expires_at, t.kind
              FROM team_invitations ti LEFT JOIN teams t ON t.id = ti.team_id
             WHERE ti.token_hash = :h
          """),
          {"h": token_hash},
        )
      ).one_or_none()
  except Exception as e:
    log.error("team invite lookup failed; treating as invalid", message=str(e))  # noqa: TRY400 - the TS log.error, no traceback
    return False
  if team_invite is None or team_invite.kind != "byra":
    return False
  return _is_live_invite_for(team_invite, email)


async def evaluate_brand_signup_gate(session: AsyncSession, *, host: str | None, email: str, invite_token: str | None = None) -> BrandSignupGateResult:
  """Whether a signup with `email` may proceed on `host`: allowed when the host has no brand, the brand is open, the
  email is allowlisted, or a valid invite token rides along."""
  if host:
    resolved = await companies_service.resolve_brand_result_by_host(host)
    brand, lookup_failed = resolved.brand, resolved.lookup_failed
  else:
    brand, lookup_failed = None, False
  if lookup_failed:
    log.error("brand lookup failed; refusing to decide signup gate")
    return BrandSignupGateResult(allowed=False, brand=None, lookup_failed=True)
  if brand is None:
    return BrandSignupGateResult(allowed=True, brand=None, via="no_brand")
  if brand.signup_mode != "invite_only":
    return BrandSignupGateResult(allowed=True, brand=brand, via="open")

  if await is_email_on_brand_allowlist(session, brand.id, email):
    return BrandSignupGateResult(allowed=True, brand=brand, via="allowlist")

  if invite_token and await _is_valid_invite_for_email(session, invite_token, email):
    return BrandSignupGateResult(allowed=True, brand=brand, via="invite")

  # Observability, not enumeration: the brand and outcome, never the attempted address.
  log.info("signup blocked on invite-only brand domain", brandId=brand.id, domain=brand.domain)
  return BrandSignupGateResult(allowed=False, brand=brand)


async def resolve_brand_domain_bounce(
  session: AsyncSession,
  *,
  host: str,
  user_email: str | None,
  team_ids: list[str],
  company_team_ids: list[str | None],
  has_pending_invite_cookie: bool,
  canonical_app_url: str,
) -> str | None:
  """Logged-in counterpart of the gate: on an invite-only brand host, a session that does not belong to the brand is
  sent to the canonical URL. A navigation rule, not a security boundary. Returns the URL to redirect to, or None."""
  brand = await companies_service.resolve_brand_by_host(host) if host else None
  if brand is None or brand.signup_mode != "invite_only":
    return None

  if brand.team_id in team_ids:
    return None
  if any(team_id == brand.team_id for team_id in company_team_ids):
    return None
  if has_pending_invite_cookie:
    return None

  if user_email and await is_email_on_brand_allowlist(session, brand.id, user_email):
    return None

  # Never bounce onto the same host, and never without a canonical URL.
  canonical_host = url_hostname(canonical_app_url) if canonical_app_url else None
  if not canonical_host or canonical_host == companies_service.normalize_host(host):
    return None

  log.info("bouncing non-member session off invite-only brand domain", brandId=brand.id, domain=brand.domain)
  return canonical_app_url


def read_invite_token_from_cookie_header(header: str | None) -> str | None:
  """The pending-invite token from a raw Cookie header."""
  if not header:
    return None
  for part in header.split(";"):
    eq = part.find("=")
    if eq == -1:
      continue
    if part[:eq].strip() != INVITE_COOKIE_NAME:
      continue
    value = part[eq + 1 :].strip()
    if not value:
      return None
    # decodeURIComponent throws (and the raw value is kept) on a stray % or an invalid UTF-8 sequence.
    if re.search(r"%(?![0-9A-Fa-f]{2})", value):
      return value
    try:
      return unquote(value, errors="strict")
    except UnicodeDecodeError:
      return value
  return None
