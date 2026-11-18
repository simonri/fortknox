"""Party services other modules call (tenancy's onboarding search and company creation read SCB through these).

The SCB seams were stubs until parties.api.01 ported src/lib/parties/scb/*; they now run the real client
(api.parties.scb). The names and signatures stay what the callers were written against.
"""

from api.parties.scb.client import ScbCandidate, ScbLookupResult, ScbSearchResult, create_scb_client
from api.parties.scb.config import is_scb_configured, scb_config_from_env
from api.parties.scb.map import ScbFact
from api.parties.scb.org_number import is_legal_person_org_number
from api.parties.scb.transport import ScbApiError

__all__ = [
  "ScbApiError",
  "ScbCandidate",
  "ScbFact",
  "ScbLookupResult",
  "ScbSearchResult",
  "is_legal_person_org_number",
  "is_scb_configured",
  "scb_lookup_by_org_number",
  "scb_search_by_name",
]


async def scb_search_by_name(query: str, *, include_sole_traders: bool) -> ScbSearchResult:
  """createScbClient(scbConfigFromEnv()).searchByName(q, {includeSoleTraders}): registered names starting with (or,
  failing that, containing) the query. Raises ScbApiError."""
  return await create_scb_client(scb_config_from_env()).search_by_name(query, include_sole_traders=include_sole_traders)


async def scb_lookup_by_org_number(org_number: str, *, timeout_ms: int) -> ScbLookupResult:
  """createScbClient({...scbConfigFromEnv(), timeoutMs}).lookupByOrgNumber(orgNumber): the register row for one
  organisationsnummer mapped to facts (factsFromScbCompany). Raises ScbApiError."""
  config = scb_config_from_env()
  return await create_scb_client(
    type(config)(base_url=config.base_url, pfx=config.pfx, passphrase=config.passphrase, timeout_ms=timeout_ms)
  ).lookup_by_org_number(org_number)
