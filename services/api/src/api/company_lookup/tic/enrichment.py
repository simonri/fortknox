"""The CompanyRoles of a completed BankID session, cached for the /select-company picker (fetchAndStoreEnrichment of
src/extensions/general/tic/index.ts).

Stored in `bankid_enrichment` (user-keyed), since enrichment runs before the user has a company. SPAR is requested so that TIC completes
the enrichment, and never stored: the personnummer is hashed and encrypted in `bankid_identities`, the names live there too, and nothing
reads the address. CompanyRoles carries national ids too, because a sole trader's organisationsnummer is the personnummer: only the
person's own firm is kept (own_company_roles), and never a role in another person's firm (crm#1456). The row is the user's own personal
data and goes with the account."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message, sqlstate
from api.common.logger import create_logger
from api.company_lookup.own_firm import own_company_roles
from api.company_lookup.tic import bankid_client
from api.company_lookup.tic.bankid_types import EnrichmentData
from api.company_lookup.tic.repository import BankIdRepository

log = create_logger("tic/bankid")

_USABLE = ("completed", "partiallycompleted")


def _hint(error: str) -> str | None:
  """What TIC's refusals mean: they come as a body field with HTTP 200, and one is misleading."""
  if error == "Session not completed":
    # Most often a requested type that is not enabled on the tenant; else a session that never went through the consent dialog.
    return "Likely cause: a requested enrichment type is not enabled on the TIC tenant. Compare GET /enrichment/types with the requested types."
  if "not enabled" in error.lower():
    return "Enrichment explicitly disabled on TIC tenant: contact support@tic.io."
  if "too old" in error.lower():
    return ">30 min between auth completion and enrichment call: check for slow server-side work between /bankid/complete and the enrichment."
  return None


def _log_shape(data: EnrichmentData) -> None:
  """Flat booleans and counts, no personal data."""
  roles = data.get("companyRoles") or []
  spar = data.get("spar") or {}
  first = roles[0] if roles else None
  log.info(
    "enrichment data shape",
    {
      "companyCount": len(roles),
      "firstRoleStatuses": {
        "companyStatus": first.get("companyStatus"),
        "positionEndIsNull": "positionEnd" in first and first["positionEnd"] is None,
        "positionTypes": first.get("positionTypes"),
        "legalEntityType": first.get("legalEntityType"),
      }
      if first
      else None,
      "hasSpar": bool(spar),
      "sparHasAddress": bool(spar.get("Folkbokforingsadress_SvenskAdress_Utdelningsadress1")),
      "sparHasProtection": bool(spar.get("Skydd_Sekretessmarkering") or spar.get("Skydd_SkyddadFolkbokforing")),
    },
  )


def _timestamp(value: str | None) -> datetime | None:
  if value is None:
    return None
  parsed = datetime.fromisoformat(value)
  return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def fetch_and_store_enrichment(session: AsyncSession, session_id: str, user_id: UUID, personal_number: str) -> None:
  """Never fails the caller: BankID must work with enrichment down, so every failure is logged and swallowed."""
  try:
    enrichment = await bankid_client.request_enrichment(session_id, ["SPAR", "CompanyRoles"])
    log.info(
      "enrichment request returned",
      {
        "status": enrichment.get("status"),
        "requestedTypes": enrichment.get("requestedTypes"),
        "completedTypes": enrichment.get("completedTypes"),
        "hasSecureUrl": bool(enrichment.get("secureUrl")),
      },
    )
    if str(enrichment.get("status") or "").lower() not in _USABLE or not enrichment.get("secureUrl"):
      # Without secureUrl, a time-limited token.
      diagnostic = {key: value for key, value in enrichment.items() if key != "secureUrl"}
      log.warn("enrichment not usable", {**diagnostic, "hint": _hint(enrichment.get("error") or "")})
      return

    data = await bankid_client.fetch_enrichment_data(enrichment["secureUrl"])
    _log_shape(data)

    roles = data.get("companyRoles") or []
    company_roles = own_company_roles(roles, personal_number)
    if len(company_roles) < len(roles):
      log.info("enrichment dropped sole-trader roles that are not the user's own firm", {"dropped": len(roles) - len(company_roles)})
    stored = await BankIdRepository(session).upsert_enrichment(user_id, company_roles, _timestamp(data.get("enrichedAtUtc")))
    if stored.error is not None:
      log.warn("enrichment upsert failed (non-blocking)", {"message": db_message(stored.error), "code": sqlstate(stored.error)})
    else:
      log.info("enrichment persisted to bankid_enrichment", {"roleCount": len(company_roles)})
  except Exception as error:
    log.warn("enrichment failed (non-blocking)", error)
