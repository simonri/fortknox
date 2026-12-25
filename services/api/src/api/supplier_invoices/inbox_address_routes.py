"""The invoice inbox's address routes (src/extensions/general/invoice-inbox/index.ts): the company's shared inbox
address, a new one (rotation, or a rename that keeps the old one receiving) and the stop of an earlier one."""

from typing import Annotated

from pydantic import ConfigDict
from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import Response

from api.common.js_error import error_message
from api.common.js_json import json_parse
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZodModel, js_trim, max_len, min_len, safe_parse, trim
from api.documents import repository
from api.documents.inbox_address import inbox_address_carries_name
from api.integrations.types import ExtensionContext
from api.settings import settings
from api.supplier_invoices import inbox_provisioning
from api.supplier_invoices.inbox_common import extension_log, respond, unauthorized


class RotateInboxSchema(ZodModel):
  """POST /inbox/rotate: an empty body rotates; keep_previous renames."""

  model_config = ConfigDict(extra="forbid")

  keep_previous: bool = OMIT


class StopPreviousInboxSchema(ZodModel):
  """POST /inbox/previous/stop: one earlier address, as GET /inbox/address lists it."""

  model_config = ConfigDict(extra="forbid")

  address: Annotated[str, trim(), min_len(1), max_len(320)]


def _forbidden() -> Response:
  return respond({"error": "Behörighet saknas."}, 403)


async def _is_company_admin(ctx: ExtensionContext) -> bool:
  """The route's owner/admin check (company_members.role)."""
  role = (
    await ctx.session.execute(
      text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"),
      {"c": str(ctx.company_id), "u": str(ctx.user_id)},
    )
  ).scalar_one_or_none()
  return role in ("owner", "admin")


# ── GET /inbox/address ────────────────────────────────────────────────────────────────────────────────────────────


async def _previous_addresses(ctx: ExtensionContext, domain: str) -> list[str] | None:
  """Earlier addresses a rename kept: they still receive. None when unread."""
  try:
    previous = await inbox_provisioning.list_previous_inboxes(ctx.session, ctx.company_id)
  except Exception:
    return None
  return [inbox_provisioning.compose_inbox_address(local_part, domain) for local_part in previous]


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
    # Read alongside, never a reason to fail the address: null when unread.
    previous = await _previous_addresses(ctx, domain)
    company = (await repository.fetch(ctx.session, "SELECT name FROM companies WHERE id = CAST(:c AS uuid)", {"c": str(ctx.company_id)})).first
    company_name = company.get("name") if company is not None else None
    return respond(
      {
        "data": {
          "address": inbox_provisioning.compose_inbox_address(inbox["local_part"], domain),
          "local_part": inbox["local_part"],
          "status": inbox["status"],
          "created_at": inbox["created_at"],
          # A rename leaves the address alone (suppliers send to it): false once it no longer carries the company's
          # name (crm#1334).
          "carries_company_name": inbox_address_carries_name(inbox["local_part"], company_name) if company_name else None,
          "previous": previous,
        }
      }
    )
  except Exception as err:
    return respond({"error": error_message(err) or "Failed to load inbox"}, 500)


# ── POST /inbox/rotate, POST /inbox/previous/stop ─────────────────────────────────────────────────────────────────


async def _keep_previous(request: Request) -> bool | None:
  """The body's keep_previous, False for an empty body; None when the body is malformed."""
  raw = await request.body()
  body = {}
  if js_trim(raw.decode("utf-8", errors="replace")):
    try:
      body = json_parse(raw)
    except (ValueError, RecursionError):
      return None
  parsed = safe_parse(RotateInboxSchema, body)
  return parsed.data.keep_previous is True if parsed.data is not None else None


async def rotate_inbox(request: Request, ctx: ExtensionContext | None) -> Response:
  """Owner/admin only. No body: a new address, every old one stops (410). keep_previous: a new address with the company's
  current name while the old one keeps receiving (crm#1334); refused with 409 when the address already carries the name."""
  if ctx is None:
    return unauthorized()
  domain = settings.MAIL_INBOUND_DOMAIN
  if not domain:
    return respond({"error": "RESEND_INBOUND_DOMAIN not configured"}, 503)
  keep_previous = await _keep_previous(request)
  if keep_previous is None:
    return respond({"error": "Ogiltig begäran."}, 400)
  if not await _is_company_admin(ctx):
    return _forbidden()
  try:
    mint = inbox_provisioning.rename_company_inbox if keep_previous else inbox_provisioning.rotate_company_inbox
    new_inbox = await mint(ctx.session, ctx.company_id)
    return respond(
      {
        "data": {
          "address": inbox_provisioning.compose_inbox_address(new_inbox["local_part"], domain),
          "local_part": new_inbox["local_part"],
          "status": new_inbox["status"],
        }
      }
    )
  except inbox_provisioning.InboxRenameRefused as refused:
    if refused.reason == "unchanged":
      return respond({"error": "Inkorgsadressen har redan bolagets namn."}, 409)
    return respond({"error": "Bolaget har ingen inkorgsadress att byta."}, 404)
  except Exception as err:
    extension_log.error("[invoice-inbox/inbox/rotate] Failed:", {"error": error_message(err)})
    return respond({"error": error_message(err) or "Rotation failed"}, 500)


async def stop_previous_address(request: Request, ctx: ExtensionContext | None) -> Response:
  """Owner/admin only (crm#1209). One address a rename kept stops receiving (410 from then on) and leaves the list; what
  came in through it stays. The active address is never stopped here: rotation is the tool for that."""
  if ctx is None:
    return unauthorized()
  try:
    body = await validate_body(request, StopPreviousInboxSchema)
  except ValidationFailed as failed:
    return failed.response
  if not await _is_company_admin(ctx):
    return _forbidden()

  # The list shows full addresses; the row holds the part before the @.
  address = body.address.lower()
  at = address.rfind("@")
  local_part = address if at == -1 else address[:at]
  try:
    if not await inbox_provisioning.stop_previous_inbox(ctx.session, ctx.company_id, local_part):
      return respond({"error": "Adressen finns inte bland bolagets tidigare adresser."}, 404)
    return respond({"data": {"stopped": True}})
  except Exception as err:
    extension_log.error("[invoice-inbox/inbox/previous/stop] Failed:", {"error": error_message(err)})
    return respond({"error": "Adressen kunde inte stängas."}, 500)
