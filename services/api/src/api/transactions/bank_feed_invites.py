"""The signatory link (port of src/lib/bank-feed/invites.ts, ported early by banking.api.10): a company admin, or the
byrå member acting for the company, sends the firmatecknare a signed, expiring link. The firmatecknare opens
/koppla/<token> without a Fortknox login and runs the bank consent for that company through Open Payments (BankID),
optionally followed by the payments verification form.

The token IS the authentication on the public surface, so it is treated as a credential: 32 random bytes, sha256-hashed
at rest (the clear token exists only in the URL and the mail that carried it), valid 7 days, consumed when the accounts
are selected. The public routes act as the person who sent the link (bank_connections.user_id); the personnummer the
firmatecknare types goes to the bank and is never stored.

A session replaces the TS's Supabase client: the owner/admin check of the RLS insert policy is the caller's
(require_admin on the route, `check_admin` here).
"""

import base64
import hashlib
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent_service
from api.bookkeeping.rows import pg_row
from api.common.zod import js_trim
from api.companies.attribution import acting_byra_name
from api.invoices.service import OperationOutcome
from api.mailer import brand_sender, send_bank_connect_invite
from api.transactions.bank_aggregator import aggregator_of
from api.transactions.operation_context import OperationContext

BANK_CONNECT_INVITE_TTL_DAYS = 7

CONSUMED_INVITE_GRACE_MS = 2 * 60 * 60 * 1000
"""Selecting the accounts consumes the link, but the same sitting still has calls to make: Svea's second consent, the
first sync, the verification form. Those follow-up routes keep answering for this long after consumption."""

# 32 bytes base64url = 43 chars, alphabet [A-Za-z0-9_-].
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")

_INVITE_COLUMNS = (
  "id, company_id, created_by, bic, replace_connection_id, offer_payments, recipient_email, mail_sent_at, expires_at, consumed_at, connection_id, created_at"
)
_ADMIN_REQUIRED_SV = "Bara företagets ägare eller en administratör kan skicka en länk till firmatecknaren."


def iso_ms(moment: datetime) -> str:
  """`date.toISOString()`."""
  return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def generate_invite_token() -> tuple[str, str]:
  """generateInviteToken: `(token, hash)`."""
  token = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
  return token, hash_invite_token(token)


def hash_invite_token(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()


def is_valid_invite_token_format(token: str) -> bool:
  return _TOKEN_RE.fullmatch(token) is not None


def signatory_link_url(base_url: str, token: str) -> str:
  """The URL the firmatecknare opens: `<base>/koppla/<token>`."""
  return f"{base_url.rstrip('/')}/koppla/{token}"


def invite_expires_at(now: datetime | None = None) -> datetime:
  return (now or datetime.now(UTC)) + timedelta(days=BANK_CONNECT_INVITE_TTL_DAYS)


async def _find_replaced_connection(session: AsyncSession, company_id: UUID, connection_id: str) -> dict[str, Any] | OperationOutcome:
  """The company's live connection a link replaces, or the NOT_FOUND the mint and its preview both answer."""
  row = (
    (
      await session.execute(
        text("SELECT id, status, bank_name, aggregator FROM bank_connections WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"),
        {"id": str(connection_id), "c": company_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None or row["status"] == "revoked":
    return OperationOutcome(ok=False, code="NOT_FOUND", details={"field": "replace_connection_id"})
  return pg_row(row)


async def create_signatory_link(
  session: AsyncSession,
  *,
  company_id: UUID,
  created_by: UUID,
  bic: str | None = None,
  replace_connection_id: str | None = None,
  offer_payments: bool,
  recipient_email: str | None = None,
  now: datetime | None = None,
) -> OperationOutcome:
  """createSignatoryLink: `{invite_id, url, token, expires_at}`. The connection a switch or a renewal replaces must be
  one of the company's; the URL base is the brand of the company (its byrå's domain when it has one, else the canonical
  app URL). Only the URL and the mail carry the clear token; never store or log it."""
  if replace_connection_id:
    replaced = await _find_replaced_connection(session, company_id, replace_connection_id)
    if isinstance(replaced, OperationOutcome):
      return replaced
  token, token_hash = generate_invite_token()
  expires_at = invite_expires_at(now)
  try:
    async with session.begin_nested():
      invite_id = (
        await session.execute(
          text("""
            INSERT INTO bank_connect_invites (company_id, created_by, token_hash, bic, replace_connection_id, offer_payments, recipient_email, expires_at)
            VALUES (:c, :u, :h, :bic, CAST(CAST(:r AS text) AS uuid), :p, :e, :x) RETURNING id
          """),
          {
            "c": company_id,
            "u": created_by,
            "h": token_hash,
            "bic": bic.upper() if bic is not None else None,
            "r": str(replace_connection_id) if replace_connection_id else None,
            "p": offer_payments,
            "e": (js_trim(recipient_email).lower() if recipient_email else "") or None,
            "x": expires_at,
          },
        )
      ).scalar_one()
  except Exception as e:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=e)
  base_url = await brand_sender.get_base_url_for_company(company_id)
  return OperationOutcome(
    ok=True, data={"invite_id": str(invite_id), "url": signatory_link_url(base_url, token), "token": token, "expires_at": iso_ms(expires_at)}
  )


async def issue_signatory_link(ctx: OperationContext, input_: Mapping[str, Any], *, check_admin: bool = True) -> OperationOutcome:
  """issueSignatoryLink: create a signatory link for the company in the context and, when a recipient is given, mail it:
  the one path behind the session route, the operation and the switch campaign's mail. `input` is `{bic?,
  replaceConnectionId?, offerPayments, recipientEmail?, bankName?}`; the answer `{invite_id, url, expires_at,
  email_sent}`. Owners and admins only: the session route asks through require_admin, every other door here."""
  if check_admin:
    refused = await agent_service.require_company_admin(ctx.session, ctx.user_id, ctx.company_id, _ADMIN_REQUIRED_SV)
    if refused is not None:
      return refused
  replace_connection_id = input_.get("replaceConnectionId")
  created = await create_signatory_link(
    ctx.session,
    company_id=ctx.company_id,
    created_by=ctx.user_id,
    bic=input_.get("bic"),
    replace_connection_id=replace_connection_id,
    offer_payments=input_["offerPayments"],
    recipient_email=input_.get("recipientEmail"),
  )
  if not created.ok:
    return created
  link = created.data
  email_sent = False
  recipient = js_trim(input_.get("recipientEmail") or "")
  if recipient:
    description = await describe_invite(ctx.session, {"company_id": ctx.company_id, "created_by": ctx.user_id, "replace_connection_id": replace_connection_id})
    email_sent = await send_bank_connect_invite.send_bank_connect_invite_mail(
      company_id=ctx.company_id,
      company_name=description.company_name,
      requester=description.requester,
      bank_name=js_trim(input_.get("bankName") or "") or (description.replaced or {}).get("bank_name") or None,
      email=recipient,
      url=link["url"],
      offer_payments=input_["offerPayments"],
      log=ctx.log,
    )
    if email_sent:
      try:
        async with ctx.session.begin_nested():
          await mark_invite_mailed(ctx.session, link["invite_id"])
      except Exception as e:
        ctx.log.warning("signatory link mail not logged on the row", message=str(e))
  return OperationOutcome(
    ok=True, data={"invite_id": link["invite_id"], "url": link["url"], "expires_at": link["expires_at"], "email_sent": email_sent}, created=True
  )


async def preview_signatory_link(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """previewSignatoryLink: what issue_signatory_link would do, with every rule it applies and nothing minted: the staging
  preview an approver reads, and the ?dry_run=true answer. The URL is the credential, so it exists only after the real
  call."""
  refused = await agent_service.require_company_admin(ctx.session, ctx.user_id, ctx.company_id, _ADMIN_REQUIRED_SV)
  if refused is not None:
    return refused
  replaces: dict[str, Any] | None = None
  if input_.get("replaceConnectionId"):
    replaced = await _find_replaced_connection(ctx.session, ctx.company_id, input_["replaceConnectionId"])
    if isinstance(replaced, OperationOutcome):
      return replaced
    aggregator = aggregator_of(replaced)
    replaces = {
      "connection_id": replaced["id"],
      "bank_name": replaced["bank_name"],
      "aggregator": aggregator,
      "kind": "renewal" if aggregator == "open_payments" else "switch",
    }
  recipient = js_trim(input_.get("recipientEmail") or "").lower() or None
  bic = input_.get("bic")
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "bic": bic.upper() if bic is not None else None,
      "bank_name": js_trim(input_.get("bankName") or "") or (replaces or {}).get("bank_name") or None,
      "replaces": replaces,
      "recipient_email": recipient,
      "email_will_be_sent": recipient is not None,
      "offer_payments": input_["offerPayments"],
      "valid_days": BANK_CONNECT_INVITE_TTL_DAYS,
      "url": None,
    },
  )


@dataclass(frozen=True, slots=True)
class ResolvedInvite:
  """ResolveInviteResult: the row, or why there is none."""

  ok: bool
  invite: dict[str, Any] | None = None
  reason: Literal["invalid_format", "not_found", "expired", "consumed"] | None = None


async def resolve_invite_token(session: AsyncSession, token: str, *, allow_consumed_within_ms: float = 0, now: datetime | None = None) -> ResolvedInvite:
  """Resolve a clear token from the public surface (the code is the only guard: strict hash equality, then expiry and
  consumption). `allow_consumed_within_ms` lets the follow-up routes of the sitting that consumed the link keep working.
  Never log the token."""
  if not is_valid_invite_token_format(token):
    return ResolvedInvite(ok=False, reason="invalid_format")
  row = (
    (await session.execute(text(f"SELECT {_INVITE_COLUMNS} FROM bank_connect_invites WHERE token_hash = :h"), {"h": hash_invite_token(token)}))
    .mappings()
    .one_or_none()
  )
  if row is None:
    return ResolvedInvite(ok=False, reason="not_found")
  at = now or datetime.now(UTC)
  if row["expires_at"] <= at:
    return ResolvedInvite(ok=False, reason="expired")
  if row["consumed_at"] is not None and (allow_consumed_within_ms <= 0 or row["consumed_at"] + timedelta(milliseconds=allow_consumed_within_ms) <= at):
    return ResolvedInvite(ok=False, reason="consumed")
  return ResolvedInvite(ok=True, invite=pg_row(row))


async def consume_invite(session: AsyncSession, invite_id: str, connection_id: str, now: datetime | None = None) -> None:
  """The accounts are selected: the link has done its work and names the connection it made."""
  await session.execute(
    text("""
      UPDATE bank_connect_invites SET consumed_at = :now, connection_id = CAST(CAST(:conn AS text) AS uuid)
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND consumed_at IS NULL
    """),
    {"now": now or datetime.now(UTC), "conn": connection_id, "id": invite_id},
  )


async def mark_invite_mailed(session: AsyncSession, invite_id: str, now: datetime | None = None) -> None:
  """The link went out by mail: the row records when."""
  await session.execute(
    text("UPDATE bank_connect_invites SET mail_sent_at = :now WHERE id = CAST(CAST(:id AS text) AS uuid)"), {"now": now or datetime.now(UTC), "id": invite_id}
  )


@dataclass(frozen=True, slots=True)
class InviteDescription:
  """`requester`: the byrå's name when the sender acts through the company's team, else the company's own name.
  `replaced`: `{connection_id, bank_name, bic, kind}`, the connection the link replaces and whether it is an Enable
  Banking row ('switch') or an Open Payments one ('renew')."""

  company_name: str
  requester: str
  replaced: dict[str, Any] | None


async def describe_invite(session: AsyncSession, invite: Mapping[str, Any]) -> InviteDescription:
  """describeInvite: what the public page (and the mail) say about a link: the company, who asked and the bank being
  replaced."""
  company = (
    await session.execute(text("SELECT name, team_id FROM companies WHERE id = CAST(CAST(:id AS text) AS uuid)"), {"id": str(invite["company_id"])})
  ).one_or_none()
  company_name = (js_trim(company.name) if company is not None and company.name else "") or "Företaget"
  requester = await acting_byra_name(session, company.team_id if company is not None else None, invite["created_by"])

  replaced: dict[str, Any] | None = None
  if invite.get("replace_connection_id"):
    row = (
      (
        await session.execute(
          text("""
            SELECT id, bank_name, bic, aggregator, provider, status FROM bank_connections
            WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
          """),
          {"id": str(invite["replace_connection_id"]), "c": str(invite["company_id"])},
        )
      )
      .mappings()
      .one_or_none()
    )
    if row is not None and row["status"] != "revoked":
      replaced = {
        "connection_id": str(row["id"]),
        "bank_name": row["bank_name"],
        "bic": row["bic"],
        "kind": "renew" if aggregator_of(row) == "open_payments" else "switch",
      }
  return InviteDescription(company_name=company_name, requester=requester if requester is not None else company_name, replaced=replaced)
