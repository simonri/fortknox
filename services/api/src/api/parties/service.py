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
