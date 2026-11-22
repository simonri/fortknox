"""The invoice inbox's address routes (src/extensions/general/invoice-inbox/index.ts, purchasing.api.02): the
company's shared inbox address and its rotation, and the custom inbound domain (read, claim, re-verify, remove).

The default is the Fortnox-style shared address plus forwarding; own-domain inbound is fully built but not exposed
(product decision 2026-07-02): the /inbox/domain routes answer 403 FEATURE_DISABLED unless
INBOX_CUSTOM_DOMAINS_ENABLED is exactly "true".
"""

from typing import Annotated

from starlette.requests import Request
from starlette.responses import Response

from api.common.js_error import error_message
from api.common.zod import ZodModel, ZodValidationError, ZString, max_len, min_len, parse, trim
from api.integrations.types import ExtensionContext
from api.settings import settings
from api.supplier_invoices import custom_domains, inbox_provisioning
from api.supplier_invoices.inbox_common import (
  BodyError,
  check_inbox_quota,
  extension_log,
  read_json,
  respond,
  retry_after_header,
  unauthorized,
  zod_error_message,
)
from api.supplier_invoices.upload_and_extract import is_sandbox_company


class ClaimDomainSchema(ZodModel):
  """Length-capped only: the real validation (punycode, hostname shape, blocklist) lives in normalize_inbound_domain
  and validate_claimable_domain so every caller gets the same rules."""

  domain: Annotated[ZString, trim(), min_len(1), max_len(255)]


def _custom_domains_enabled() -> bool:
  return settings.INBOX_CUSTOM_DOMAINS_ENABLED == "true"


def _custom_domains_disabled() -> Response:
  return respond({"error": "Egen domän är inte tillgänglig.", "code": "FEATURE_DISABLED"}, 403)


def _forbidden() -> Response:
  return respond({"error": "Behörighet saknas."}, 403)


def _result(result: custom_domains.CustomDomainResult) -> Response:
  if not result.ok:
    return respond({"error": result.error}, result.status)
  return respond({"data": result.data})


# ── GET /inbox/address, POST /inbox/rotate ────────────────────────────────────────────────────────────────────────


async def inbox_address(_request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  domain = settings.MAIL_INBOUND_DOMAIN
  if not domain:
    return respond({"error": "RESEND_INBOUND_DOMAIN not configured"}, 503)
  try:
    inbox = await inbox_provisioning.get_active_inbox(ctx.session, ctx.company_id)
    if inbox is None:
      return respond({"error": "No active inbox"}, 404)
    return respond(
      {
        "data": {
          "address": inbox_provisioning.compose_inbox_address(inbox["local_part"], domain),
          "local_part": inbox["local_part"],
          "status": inbox["status"],
          "created_at": inbox["created_at"],
        }
      }
    )
  except Exception as err:
    return respond({"error": error_message(err) or "Failed to load inbox"}, 500)


async def rotate_inbox(_request: Request, ctx: ExtensionContext | None) -> Response:
  """Owner/admin only."""
  if ctx is None:
    return unauthorized()
  domain = settings.MAIL_INBOUND_DOMAIN
  if not domain:
    return respond({"error": "RESEND_INBOUND_DOMAIN not configured"}, 503)
  if not await custom_domains.is_company_admin(ctx.session, ctx.user_id, ctx.company_id):
    return _forbidden()
  try:
    new_inbox = await inbox_provisioning.rotate_company_inbox(ctx.session, ctx.company_id)
    return respond(
      {
        "data": {
          "address": inbox_provisioning.compose_inbox_address(new_inbox["local_part"], domain),
          "local_part": new_inbox["local_part"],
          "status": new_inbox["status"],
        }
      }
    )
  except Exception as err:
    extension_log.error("[invoice-inbox/inbox/rotate] Failed:", {"error": error_message(err)})
    return respond({"error": error_message(err) or "Rotation failed"}, 500)


# ── /inbox/domain ─────────────────────────────────────────────────────────────────────────────────────────────────


async def get_domain(_request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  if not _custom_domains_enabled():
    return _custom_domains_disabled()
  try:
    # None when the company has no custom domain: the UI renders the claim form.
    return respond({"data": await custom_domains.get_custom_domain(ctx.session, ctx.company_id)})
  except Exception as err:
    return respond({"error": error_message(err) or "Failed to load domain"}, 500)


async def claim_domain(request: Request, ctx: ExtensionContext | None) -> Response:
  """Owner/admin only, never in a sandbox (anonymous 24h demo accounts registering domains in our Resend account),
  and on the per-company inbox quota (claiming hits the Resend domains API)."""
  if ctx is None:
    return unauthorized()
  if not _custom_domains_enabled():
    return _custom_domains_disabled()
  if not await custom_domains.is_company_admin(ctx.session, ctx.user_id, ctx.company_id):
    return _forbidden()
  if await is_sandbox_company(ctx.session, ctx.company_id):
    return respond({"error": "Egen domän är inte tillgänglig i sandlådan."}, 403)

  limit = await check_inbox_quota(ctx.session, ctx.company_id)
  if not limit.ok:
    return respond({"error": "För många förfrågningar, försök igen om en stund.", "retry_after": limit.retry_after_sec}, 429, retry_after_header(limit))

  try:
    raw = await read_json(request)
    try:
      body = parse(ClaimDomainSchema, raw)
    except ZodValidationError as e:
      raise BodyError(zod_error_message(e)) from e
  except BodyError as e:
    return respond({"error": e.message}, 400)

  return _result(await custom_domains.claim_custom_domain(ctx.session, ctx.company_id, body.domain))


async def verify_domain(_request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  if not _custom_domains_enabled():
    return _custom_domains_disabled()
  if not await custom_domains.is_company_admin(ctx.session, ctx.user_id, ctx.company_id):
    return _forbidden()
  # verify() triggers a DNS check at Resend: rate-limit the button.
  limit = await check_inbox_quota(ctx.session, ctx.company_id)
  if not limit.ok:
    return respond({"error": "För många kontroller, försök igen om en stund.", "retry_after": limit.retry_after_sec}, 429, retry_after_header(limit))
  return _result(await custom_domains.check_custom_domain_verification(ctx.session, ctx.company_id))


async def remove_domain(_request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  if not _custom_domains_enabled():
    return _custom_domains_disabled()
  if not await custom_domains.is_company_admin(ctx.session, ctx.user_id, ctx.company_id):
    return _forbidden()
  return _result(await custom_domains.remove_custom_domain(ctx.session, ctx.company_id))
