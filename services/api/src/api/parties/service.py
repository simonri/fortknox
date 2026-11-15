"""Party services. Stubs for the parts other modules need before parties is ported (PLAN 4.10)."""

from dataclasses import dataclass

from api.common.port_stub import PortStub


class ScbApiError(Exception):
  """src/lib/parties/scb/transport.ts ScbApiError: an SCB företagsregister call failed with `status`."""

  def __init__(self, message: str, status: int | None = None) -> None:
    super().__init__(message)
    self.status = status


@dataclass(frozen=True, slots=True)
class ScbCandidate:
  """src/lib/parties/scb/client.ts ScbCandidate (the fields the company search reads)."""

  org_number: str
  name: str
  city: str | None
  legal_form_code: str | None
  active: bool


@dataclass(frozen=True, slots=True)
class ScbSearchResult:
  candidates: list[ScbCandidate]
  truncated: bool


def is_scb_configured() -> bool:
  """src/lib/parties/scb/config.ts isScbConfigured: the SCB certificate and credentials are set."""
  raise PortStub("src/lib/parties/scb/config.ts:isScbConfigured")


async def scb_search_by_name(query: str, *, include_sole_traders: bool) -> ScbSearchResult:
  """createScbClient(scbConfigFromEnv()).searchByName(q, {includeSoleTraders}): registered names starting with (or,
  failing that, containing) the query. Raises ScbApiError."""
  raise PortStub("src/lib/parties/scb/client.ts:createScbClient.searchByName")


def is_legal_person_org_number(org_number: str | None) -> bool:
  """src/lib/parties/scb/org-number.ts isLegalPersonOrgNumber: 10 digits whose "month" slot (positions 3-4) is 20 or
  more, i.e. a juridisk person's organisationsnummer and never a personnummer."""
  raise PortStub("src/lib/parties/scb/org-number.ts:isLegalPersonOrgNumber")


@dataclass(frozen=True, slots=True)
class ScbFact:
  """src/lib/parties/scb/map.ts ScbFact: one register fact (`field`, e.g. 'seat', and its `value`)."""

  field: str
  value: object
  reference: dict[str, object] | None = None
  valid_from: str | None = None


@dataclass(frozen=True, slots=True)
class ScbLookupResult:
  """src/lib/parties/scb/client.ts lookupByOrgNumber's result (the fields company creation reads)."""

  found: bool
  facts: list[ScbFact]


async def scb_lookup_by_org_number(org_number: str, *, timeout_ms: int) -> ScbLookupResult:
  """createScbClient({...scbConfigFromEnv(), timeoutMs}).lookupByOrgNumber(orgNumber): the register row for one
  organisationsnummer mapped to facts (factsFromScbCompany). Raises ScbApiError."""
  raise PortStub("src/lib/parties/scb/client.ts:createScbClient.lookupByOrgNumber")
