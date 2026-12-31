"""Bolagsuppgifter: TIC's company lookups and BankID (port of src/extensions/general/tic/index.ts).

The BankID signing services (bankid-signing.ts) are registered here by company_lookup.api.04; until then core finds no such service and
answers as it does with the integration off."""

import json
import re
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth.require_auth import require_auth
from api.common.invariants.org_number import is_legal_person_org_number
from api.common.logger import create_logger
from api.common.route_context import request_user
from api.common.zod import js_trim
from api.company_lookup.own_firm import offerable_search_hits, own_personal_number_hash
from api.company_lookup.service import addable_engagements
from api.company_lookup.tic import bankid_routes, lookup
from api.company_lookup.tic.profile import build_company_profile
from api.company_lookup.tic.repository import BankIdRepository
from api.company_lookup.tic.tic_types import TICAPIError, TICCompanyProfile
from api.company_lookup.tic_budget.budget import to_tic_call_purpose
from api.company_lookup.types import COMPANY_SEARCH_MIN_CHARS, LOOKUP_COMPANY_SERVICE, RegistryHint, RegistryLookupOutcome
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext
from api.parties.registry_name import display_name_from_registry
from api.parties.registry_summary import registry_summary
from api.parties.scb.client import create_scb_client
from api.parties.scb.config import is_scb_configured, scb_config_from_env

log = create_logger("tic")

_ORG_NUMBER_SEPARATORS = re.compile(r"[\s-]")


def _error(message: str, status: int) -> Response:
  return JSONResponse({"error": message}, status)


def _tic_failure(error: Exception, route: str, asked: str, fallback: str) -> Response:
  """A failed Lens call as an HTTP answer: 503 not configured, 429 rate limited, 504 timed out, 400 when TIC rejected the request, 502 for
  its own failures and the network's, 500 for anything that is not TIC's. The logger redacts the number."""
  if not isinstance(error, TICAPIError):
    log.error(f"{route}: unexpected error", {"orgNumber": asked}, error)
    return _error(fallback, 500)
  reason, message, status = "upstream failure", "TIC service is temporarily unavailable", 502
  if error.code == "NOT_CONFIGURED":
    reason, message, status = "not configured", "TIC is not configured", 503
  elif error.code == "RATE_LIMIT_EXCEEDED":
    reason, message, status = "rate limit exceeded", "Rate limit exceeded, try again later", 429
  elif error.code == "TIMEOUT":
    reason, message, status = "upstream timeout", "TIC service did not respond in time", 504
  elif error.status_code is not None and 400 <= error.status_code < 500:
    reason, message, status = "upstream rejected request", "Invalid request to TIC (upstream rejected)", 400
  log.error(f"{route}: {reason}", {"orgNumber": asked, "message": error.message, "statusCode": error.status_code, "code": error.code})
  return _error(message, status)


async def _registry_hint_from_scb(session: AsyncSession, org_number: str) -> RegistryHint | None:
  """SCB's answer for an org number TIC did not know, as a RegistryHint. None when SCB is not configured here, the number is a personnummer
  (SCB lists only juridiska personer), SCB has no row, or the call failed: the miss stands either way."""
  if not is_scb_configured() or not is_legal_person_org_number(org_number):
    return None
  try:
    found = await create_scb_client(scb_config_from_env(), session=session).lookup_by_org_number(org_number)
    if not found.found:
      return None
    registry = registry_summary([{**fact.to_dict(), "source": "registry_scb", "fetchedAt": found.fetched_at} for fact in found.facts])
    if registry is None or not registry["legal_name"]:
      return None
    address = registry["contact"]["address"]
    return {
      "source": "scb",
      "companyName": display_name_from_registry(registry["legal_name"]),
      "legalEntityType": registry["legal_form"],
      "address": {"street": address["street"], "postalCode": address["postal_code"], "city": address["city"]} if address else None,
      "registration": {"fTax": registry["registrations"]["f_tax"], "vat": registry["registrations"]["vat"]},
    }
  except Exception as error:
    log.warn("scb fallback after tic miss failed", {"orgNumber": org_number, "message": str(error)})
    return None


async def _org_number_from_body(request: Request) -> str | None:
  """The org number asked about, from the JSON body. Never a query parameter: a sole trader's is their personnummer, and a URL is copied into
  request logs and error telemetry."""
  try:
    body = json.loads(await request.body())
  except ValueError:
    return None
  value = body.get("org_number") if isinstance(body, dict) else None
  return value if isinstance(value, str) and js_trim(value) else None


async def _lookup(request: Request, _ctx: ExtensionContext | None) -> Response:
  org_number = await _org_number_from_body(request)
  if org_number is None:
    return _error("org_number is required in the request body", 400)
  cleaned = _ORG_NUMBER_SEPARATORS.sub("", org_number)
  try:
    result = await lookup.lookup_company_by_org_number(org_number, purpose="onboarding_lookup")
    if result is not None:
      return JSONResponse({"data": result})
    # Bolagsverket does not list ideella föreningar (Skatteverket issues their numbers), so a miss is normal for them; SCB does, and its
    # hint settles the form and the name for the onboarding journey.
    registry = await _registry_hint_from_scb(request.state.async_session, cleaned)
    return JSONResponse({"error": "Company not found", **({"registry": registry} if registry else {})}, 404)
  except Exception as error:
    return _tic_failure(error, "lookup", cleaned, "Failed to look up company")


async def _search(request: Request, _ctx: ExtensionContext | None) -> Response:
  """Onboarding's orgnr field also takes a company name: up to five hits in /lookup's shape. A sole trader's firm is a hit only when it is
  the caller's own (crm#1456)."""
  session: AsyncSession = request.state.async_session
  auth = await require_auth(session, await request_user(request))
  if auth.error is not None or auth.user is None:
    return auth.error or _error("Unauthorized", 401)
  query = js_trim(request.query_params.get("q") or "")
  if len(query) < COMPANY_SEARCH_MIN_CHARS:
    return _error(f"q must be at least {COMPANY_SEARCH_MIN_CHARS} characters", 400)
  try:
    found = await lookup.search_companies_for_lookup(query, purpose="onboarding_lookup")
    own_hash = await own_personal_number_hash(session, auth.user.id)
    hits = offerable_search_hits(found, lambda hit: (hit["orgNumber"], hit["result"]["legalEntityType"]), own_hash)
    return JSONResponse({"data": hits}) if hits else _error("Company not found", 404)
  except Exception as error:
    return _tic_failure(error, "search", query, "Failed to search companies")


async def lookup_company(org_number: str, charge: dict[str, Any] | None = None) -> RegistryLookupOutcome:
  """LOOKUP_COMPANY_SERVICE: the organisationsnummer lookup the v1 API serves."""
  return await lookup.lookup_company_outcome(org_number, charge)


async def fetch_company_profile(org_number: str, opts: dict[str, Any] | None = None) -> TICCompanyProfile | None:
  """The profile behind the company snapshot. `opts["purpose"]` is what its Lens calls are charged to."""
  purpose = (opts or {}).get("purpose")
  return await build_company_profile(org_number, purpose=None if purpose is None else to_tic_call_purpose(purpose))


async def addable_bankid_engagements(session: AsyncSession, user_id: UUID, member_org_numbers: Sequence[str | None]) -> list[dict[str, Any]]:
  """The BankID engagements worth offering under "Lägg till företag". Raises when the read fails."""
  return addable_engagements(await BankIdRepository(session).company_roles(user_id), member_org_numbers)


tic_extension = Extension(
  id="tic",
  name="Bolagsuppgifter",
  version="1.0.0",
  services={
    "fetchCompanyProfile": fetch_company_profile,
    LOOKUP_COMPANY_SERVICE: lookup_company,
    "addableBankIdEngagements": addable_bankid_engagements,
  },
  api_routes=[
    ApiRouteDefinition("POST", "/lookup", _lookup, skip_company_context=True),
    ApiRouteDefinition("POST", "/bankid/start", bankid_routes.start, skip_auth=True),
    ApiRouteDefinition("POST", "/bankid/poll", bankid_routes.poll, skip_auth=True),
    ApiRouteDefinition("POST", "/bankid/complete", bankid_routes.complete, skip_auth=True),
    ApiRouteDefinition("POST", "/bankid/cancel", bankid_routes.cancel, skip_auth=True),
    # A BankID signup has no company yet and must still be able to link and unlink.
    ApiRouteDefinition("POST", "/bankid/link", bankid_routes.link, skip_company_context=True),
    ApiRouteDefinition("POST", "/bankid/unlink", bankid_routes.unlink, skip_company_context=True),
    ApiRouteDefinition("GET", "/search", _search, skip_company_context=True),
  ],
)
