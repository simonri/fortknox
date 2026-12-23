"""The invoice inbox's address routes (src/extensions/general/invoice-inbox/index.ts, purchasing.api.02): the
company's shared inbox address and its rotation."""

from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import Response

from api.common.js_error import error_message
from api.integrations.types import ExtensionContext
from api.settings import settings
from api.supplier_invoices import inbox_provisioning
from api.supplier_invoices.inbox_common import extension_log, respond, unauthorized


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
  if not await _is_company_admin(ctx):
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
