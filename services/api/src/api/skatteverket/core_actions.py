"""AGI pre-validation and the manual skattekonto sync (src/extensions/general/skatteverket/lib/core-actions.ts), for the v1
operations and MCP through the extension's `services`, and for its own routes directly. Every caller has already established a
non-viewer member of the company.

Answers {ok: True, data} or {ok: False, code, http_status, error, details?} (src/lib/skatteverket/extension-actions.ts)."""

from collections.abc import Mapping
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import safe_parse, zod_output
from api.companies.capabilities import has_capability
from api.companies.entitlement_keys import CAPABILITY
from api.integrations.context_factory import create_extension_context
from api.integrations.types import ExtensionContext
from api.salary.agi.kontrollera_schemas import AGIKontrolleraHUSchema, AGIKontrolleraIUSchema
from api.skatteverket.agi_client import AgiError, agi_kontrollera_hu, agi_kontrollera_iu
from api.skatteverket.api_client import SkvAuth
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.enabled import is_skatteverket_enabled
from api.skatteverket.error_map import skv_auth_code_to_structured
from api.skatteverket.resolve_auth import NoReadAuth, ReadAuth, resolve_read_auth
from api.skatteverket.skattekonto_client import SkatteverketSkattekontoError, is_skattekonto_missing
from api.skatteverket.skattekonto_sync import SKATTEKONTO_LAST_SYNCED_AT_KEY, sync_skattekonto

type AgiUppgift = Literal["huvuduppgift", "individuppgift"]

NEEDS_RECONSENT_SV = (
  "Anslutningen mot Skatteverket har gått ut. Skatteverkets inloggning räcker i ungefär tio timmar, så detta är normalt. Anslut igen med BankID."
)
NOT_CONNECTED_SV = "Inte ansluten till Skatteverket."


def _failure(code: str, http_status: int, error: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"ok": False, "code": code, "http_status": http_status, "error": error, **({"details": details} if details else {})}


async def _gate(session: AsyncSession, company_id: str) -> dict[str, Any] | None:
  if not is_skatteverket_enabled():
    return _failure("EXTENSION_DISABLED", 503, "Skatteverket-integrationen är inte aktiverad i denna miljö.")
  if not await has_capability(session, company_id, CAPABILITY.skatteverket):
    message = "Den här funktionen kräver en betald prenumeration. Uppgradera för att fortsätta använda externa tjänster."
    return _failure("SKATTEVERKET_CAPABILITY_BLOCKED", 403, message)
  return None


def _auth_failure(err: SkatteverketAuthError) -> dict[str, Any]:
  mapped = skv_auth_code_to_structured(err.code)
  return _failure(mapped.code, mapped.http_status, err.message, {"skv_code": err.code})


_CODE_BY_STATUS = {401: "SKATTEVERKET_NOT_CONNECTED", 403: "SKATTEVERKET_ACCESS_DENIED", 429: "SKATTEVERKET_RATE_LIMITED"}


def _status_failure(status: int, error: str, kod: Any) -> dict[str, Any]:
  details = {"skv_status": status, **({"skv_kod": kod} if isinstance(kod, str | int | float) and not isinstance(kod, bool) else {})}
  return _failure(_CODE_BY_STATUS.get(status, "SKATTEVERKET_API_ERROR"), status if status in _CODE_BY_STATUS else 502, error, details)


async def validate_agi_uppgift(session: AsyncSession, user_id: str, company_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Validate one {uppgift, payload} at Skatteverket without saving anything there: data {status, fel}."""
  blocked = await _gate(session, company_id)
  if blocked:
    return blocked
  ctx = create_extension_context(session, user_id, company_id, "skatteverket")
  return await run_validate_agi_uppgift(ctx, input_["uppgift"], input_["payload"])


async def run_validate_agi_uppgift(ctx: ExtensionContext, uppgift: AgiUppgift, payload: Any) -> dict[str, Any]:
  """The validation behind the gate. The payload is checked against the v1.7 schema here: a direct service call must not forward
  an unvalidated body."""
  is_hu = uppgift == "huvuduppgift"
  parsed = safe_parse(AGIKontrolleraHUSchema if is_hu else AGIKontrolleraIUSchema, payload)
  if not parsed.success:
    issues = parsed.error.issues if parsed.error else []
    message = "HU-payload matchar inte Skatteverkets v1.7 §7-schema." if is_hu else "IU-payload matchar inte Skatteverkets v1.7 §8-schema."
    listed = [{"field": ".".join(map(str, i.path)), "message": i.message, "code": i.code} for i in issues]
    return _failure("VALIDATION_ERROR", 400, message, {"issues": listed})
  auth = SkvAuth("user", ctx.user_id, ctx.company_id)
  try:
    result = await (agi_kontrollera_hu if is_hu else agi_kontrollera_iu)(ctx.session, auth, zod_output(parsed.data))
  except SkatteverketAuthError as err:
    return _auth_failure(err)
  if isinstance(result, AgiError):
    return _status_failure(result.status, result.error, result.body.get("kod") if isinstance(result.body, dict) else None)
  return {"ok": True, "data": {"status": result.data.get("status"), "fel": result.data.get("fel") or []}}


async def _resolve_auth(session: AsyncSession, user_id: str, company_id: str) -> ReadAuth | dict[str, Any]:
  """The company's read auth: any member's connection, or a verified lasombud grant."""
  resolved = await resolve_read_auth(session, company_id, requires="lasombud", user_id=user_id)
  if not isinstance(resolved, NoReadAuth):
    return resolved
  if resolved.reason == "needs_reconsent":
    return _failure("SKATTEVERKET_NOT_CONNECTED", 401, NEEDS_RECONSENT_SV, {"skv_code": "SESSION_EXPIRED"})
  return _failure("SKATTEVERKET_NOT_CONNECTED", 401, NOT_CONNECTED_SV, {"skv_code": "NOT_CONNECTED"})


async def preview_skattekonto_sync(session: AsyncSession, user_id: str, company_id: str) -> dict[str, Any]:
  """Dry run of the sync: gate and connection, read locally. Never calls Skatteverket."""
  blocked = await _gate(session, company_id)
  if blocked:
    return blocked
  resolved = await _resolve_auth(session, user_id, company_id)
  if isinstance(resolved, dict):
    return resolved
  ctx = create_extension_context(session, user_id, company_id, "skatteverket")
  return {"ok": True, "data": {"auth_source": resolved.source, "last_synced_at": await ctx.settings.get(SKATTEKONTO_LAST_SYNCED_AT_KEY)}}


async def sync_skattekonto_now(session: AsyncSession, user_id: str, company_id: str) -> dict[str, Any]:
  """Fetch saldo and transactions and store them. Books nothing."""
  blocked = await _gate(session, company_id)
  return blocked or await run_skattekonto_sync(create_extension_context(session, user_id, company_id, "skatteverket"))


async def run_skattekonto_sync(ctx: ExtensionContext) -> dict[str, Any]:
  """The sync behind the gate. Any member may trigger it on the company's connection: the resolved auth carries the token owner's
  user id, so a refresh writes back to their row, never the caller's (#1673)."""
  resolved = await _resolve_auth(ctx.session, ctx.user_id, ctx.company_id)
  if isinstance(resolved, dict):
    return resolved
  try:
    result = await sync_skattekonto(ctx, resolved.auth, audit_user_id=ctx.user_id)
  except SkatteverketAuthError as err:
    return _auth_failure(err)
  except SkatteverketSkattekontoError as err:
    # Skatteverket keeps no skattekonto for the company (yet): its answer, instead of an unhandled 500.
    if not is_skattekonto_missing(err):
      raise
    return _status_failure(err.http_status, str(err), err.felkod)
  data = {
    "booked": result.booked,
    "upcoming": result.upcoming,
    "skipped": result.skipped,
    "saldoSkatteverket": result.saldo_skatteverket,
    "saldoKronofogden": result.saldo_kronofogden,
    "syncedAt": result.synced_at,
  }
  return {"ok": True, "data": data}
