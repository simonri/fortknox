"""The company's system connection: the ombud grant the background reads run on instead of a 65-minute personal token
(src/extensions/general/skatteverket/index.ts). The user grants the platform's org number a behörighet at Skatteverket once, with
BankID, and it is verified with a probe on the system credentials. Inert until SKATTEVERKET_SYSTEM_AUTH_MODE is on."""

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.common.errors import error_response_from_code
from api.common.logger import create_logger
from api.companies.entitlement_keys import CAPABILITY
from api.companies.entity_type import parse_entity_type
from api.integrations.types import ExtensionContext
from api.salary.rows import json_row
from api.skatteverket import connection_store, grant_probe, ombud_client, route_support
from api.skatteverket.api_client import skv_unreachable
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.connection_store import SkvCompanyConnection
from api.skatteverket.ombud_appointment import ombud_appointment
from api.skatteverket.ombud_client import OMBUD_COMPANY_GUIDE_URL, OMBUD_ROLE_KEYS, OmbudApiError
from api.skatteverket.ombud_verify_retry import ombud_verify_retry_after_seconds
from api.skatteverket.resolve_auth import current_skv_environment, is_system_read_active
from api.skatteverket.route_support import SERVICE_DOWN_STATUSES, json_answer
from api.skatteverket.service import format_redovisare
from api.skatteverket.system_auth.config import get_ombud_org_number, get_system_auth_mode, get_system_cert_info, is_system_auth_configured

log = create_logger("skatteverket")

MANUAL_PROBE_INTERVAL_SECONDS = 60
"""One register check a minute per company from a click: verify, or the appoint button's own."""


def _connection_json(connection: SkvCompanyConnection | None) -> dict[str, Any] | None:
  return json_row(asdict(connection)) if connection else None


def _probed_recently(connection: SkvCompanyConnection) -> bool:
  last = connection.lasombud_checked_at
  return last is not None and (datetime.now(UTC) - last).total_seconds() < MANUAL_PROBE_INTERVAL_SECONDS


def _rate_limited(connection: SkvCompanyConnection | None) -> bool:
  """The appoint button probes, then mints the link, whose opt-in row stamps last_probe_at alone: someone who signs within the
  minute and comes back still gets a check."""
  if connection is None or connection.lasombud_checked_at is None or not _probed_recently(connection):
    return False
  return connection.last_probe_at is None or connection.last_probe_at <= connection.lasombud_checked_at


async def show_connection(_request: Request, ctx: ExtensionContext | None) -> Response:
  """GET /system-connection: an availability read, so a company without the feature hears "not available", not a refusal."""
  if ctx is None:
    raise RuntimeError("Skatteverket's routes run in a company context")
  mode = get_system_auth_mode()
  entitled = await route_support.require_capability(ctx.session, ctx.company_id, CAPABILITY.skatteverket) is None
  if not entitled or mode == "off" or not is_system_auth_configured():
    return JSONResponse({"available": False, "mode": mode})
  connection = await connection_store.get_connection(ctx.session, ctx.company_id, current_skv_environment())
  cert = get_system_cert_info()
  return json_answer(
    {
      "available": True,
      "mode": mode,
      "environment": current_skv_environment(),
      "ombud_org_number": get_ombud_org_number(),
      "grant_url": OMBUD_COMPANY_GUIDE_URL,
      "behorigheter": [
        {"key": "lasombud", "label": "Skattekonto, bara läsbehörighet"},
        {"key": "moms_ombud", "label": "Momsdeklaration, ombud"},
      ],
      "cert": {
        "subject": cert.subject,
        "notAfter": cert.not_after,
        "daysUntilExpiry": cert.days_until_expiry,
        "expiresSoon": cert.expires_soon,
      }
      if cert
      else None,
      "connection": _connection_json(connection),
      "appointment": ombud_appointment(connection),
    }
  )


def _not_enabled() -> Response | None:
  if get_system_auth_mode() == "off" or not is_system_auth_configured():
    return JSONResponse({"error": "Systemanslutningen är inte aktiverad i denna miljö."}, 503)
  return None


async def _claimed_org_number(ctx: ExtensionContext) -> str | Response:
  """The company's own 12-digit number, once it may be claimed: contested numbers need a proof (ombud_claim_standing)."""
  result = await ctx.session.execute(text("SELECT org_number, entity_type FROM company_settings WHERE company_id = :c"), {"c": ctx.company_id})
  row = result.one_or_none()
  if row is None or not row.org_number:
    return JSONResponse({"error": "Organisationsnummer saknas. Ange det under Inställningar först."}, 400)
  org_number = format_redovisare(row.org_number, parse_entity_type(row.entity_type))
  standing = await connection_store.get_ombud_claim_standing(ctx.session, ctx.company_id, org_number)
  if standing == "clear":
    return org_number
  return error_response_from_code("ORG_NUMBER_PROVEN_TWICE" if standing == "proven_twice" else "ORG_NUMBER_CONTESTED", structlog.get_logger("skatteverket"))


async def verify_connection(_request: Request, ctx: ExtensionContext) -> Response:
  """POST /system-connection/verify: probe the grants."""
  unavailable = _not_enabled()
  if unavailable:
    return unavailable
  existing = await connection_store.get_connection(ctx.session, ctx.company_id, current_skv_environment())
  if _rate_limited(existing):
    # The wait is named, so the page can check again by itself (#206).
    wait = ombud_verify_retry_after_seconds(existing.lasombud_checked_at if existing else None, datetime.now(UTC), MANUAL_PROBE_INTERVAL_SECONDS)
    body = {"error": "Vänta en minut mellan verifieringar.", "connection": _connection_json(existing), "retry_after_seconds": wait}
    response = json_answer(body, 429)
    response.headers["Retry-After"] = str(wait)
    return response
  org_number = await _claimed_org_number(ctx)
  if isinstance(org_number, Response):
    return org_number
  result = await grant_probe.probe_company_grants(ctx.session, ctx.company_id, org_number, ctx.user_id)
  data = {"connection": _connection_json(result.connection), "lasombud": result.lasombud.stored(), "moms_ombud": result.moms_ombud.stored()}
  return json_answer({"data": data})


async def _already_appointed(ctx: ExtensionContext, org_number: str) -> SkvCompanyConnection | None:
  """The connection when every behörighet is already granted, so the button can say Klart instead of sending the user off to sign
  what is there. A row probed within the minute still answers. A check that fails answers None: the link is handed out."""
  try:
    stored = await connection_store.get_connection(ctx.session, ctx.company_id, current_skv_environment())
    if stored is None or stored.org_number != org_number or not _probed_recently(stored):
      stored = (await grant_probe.probe_company_grants(ctx.session, ctx.company_id, org_number, ctx.user_id)).connection
  except Exception as err:
    log.warn("ombud pre-check before the deep link failed; handing out the link", {"companyId": ctx.company_id, "error": str(err)})
    return None
  return stored if stored and stored.status == "verified" else None


def _ombud_service_down(err: Exception) -> bool:
  if isinstance(err, OmbudApiError):
    return err.code == "OBR_HTTP_ERROR" and err.status in SERVICE_DOWN_STATUSES
  return skv_unreachable(err)


async def create_deep_link(_request: Request, ctx: ExtensionContext) -> Response:
  """POST /system-connection/deeplink: a link into Skatteverket's e-service with the ombud and both roles filled in; the company only
  signs there. The register is asked first, so a company that has already appointed the platform gets no link."""
  unavailable = _not_enabled()
  if unavailable:
    return unavailable
  org_number = await _claimed_org_number(ctx)
  if isinstance(org_number, Response):
    return org_number
  appointed = await _already_appointed(ctx, org_number)
  if appointed:
    return json_answer({"data": {"already_appointed": True, "connection": _connection_json(appointed)}})
  try:
    link = await ombud_client.create_utse_ombud_deep_link(ctx.session, org_number, SkvAuditActor(ctx.company_id, ctx.user_id), OMBUD_ROLE_KEYS)
  except Exception as err:
    if isinstance(err, OmbudApiError):
      log.warn("ombud deep link failed", {"companyId": ctx.company_id, "code": err.code, "message": str(err)})
    if _ombud_service_down(err):
      return error_response_from_code("SKATTEVERKET_OMBUD_UNAVAILABLE", structlog.get_logger("skatteverket"), request_id=ctx.request_id, reason=str(err))
    if isinstance(err, OmbudApiError):
      return JSONResponse({"error": str(err), "code": err.code}, 502)
    raise
  # Minting the link is the opt-in: a pending row, so the hourly ombud sync, which only touches existing rows, finds the signed grant.
  opt_in = await connection_store.record_probe_result(
    ctx.session, company_id=ctx.company_id, environment=current_skv_environment(), org_number=org_number, created_by=ctx.user_id, reopened=True
  )
  if opt_in is None:
    # With the link but no row the company could sign and never be picked up.
    log.error("deep link minted but opt-in row could not be stored", {"companyId": ctx.company_id})
    return JSONResponse({"error": "Anslutningen kunde inte sparas. Försök igen."}, 500)
  return json_answer({"data": {"djuplank": link.djuplank, "roller": link.roller, "expires_on": link.expires_on}})


async def revoke_connection(_request: Request, ctx: ExtensionContext) -> Response:
  """DELETE /system-connection: stop using the system credentials for the company. The behörighet itself is withdrawn at
  skatteverket.se."""
  await connection_store.mark_connection_revoked(ctx.session, ctx.company_id, current_skv_environment())
  return JSONResponse({"success": True})


async def is_ombud_enabled() -> bool:
  """Whether companies can appoint the platform as ombud in this deployment (a service, as the two below)."""
  return is_system_read_active()


async def get_ombud_appointment(session: AsyncSession, company_id: str) -> dict[str, Any]:
  return ombud_appointment(await connection_store.get_connection(session, company_id, current_skv_environment()))
