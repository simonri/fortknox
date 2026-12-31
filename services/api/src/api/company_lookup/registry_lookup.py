"""A company in the public register by organisationsnummer (port of src/lib/company-lookup/registry-lookup.ts)."""

from typing import TypedDict

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.company_lookup.types import LOOKUP_COMPANY_SERVICE, RegistryLookupOutcome
from api.integrations.registry import extension_registry

log = create_logger("company-lookup")


class LookupCharge(TypedDict):
  """What the call is charged to in the lookup budget (api.company_lookup.tic_budget): the share and, for mcp_lookup, the daily cap per
  subject."""

  purpose: str
  subject: str | None


async def lookup_company_in_registry(org_number: str, charge: LookupCharge) -> RegistryLookupOutcome:
  """Asks the extension that provides LOOKUP_COMPANY_SERVICE, found in the registry because core never imports extension code. Without a
  provider (switched off, or an install without it) the register is unavailable: not_configured."""
  provider = next((e for e in extension_registry.get_all() if callable((e.services or {}).get(LOOKUP_COMPANY_SERVICE))), None)
  if provider is None or provider.services is None:
    return {"status": "unavailable", "reason": "not_configured"}
  try:
    return await provider.services[LOOKUP_COMPANY_SERVICE](org_number, charge)
  except Exception as error:
    # The provider answers the register's own failures itself. Anything it raises (a reply it could not read, its own bug) is still no
    # answer to the caller, logged so that a bug stays visible.
    log.error("registry lookup failed", {"provider": provider.id, "error": error_message(error)})  # noqa: TRY400
    return {"status": "unavailable", "reason": "registry_error"}
