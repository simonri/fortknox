"""Company lookup services. Stubs for the parts other modules need before company_lookup is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub

# src/lib/company-lookup/types.ts COMPANY_SUGGEST_MAX (stub value copied verbatim): rows the picker shows.
COMPANY_SUGGEST_MAX = 6


def to_company_suggestion(candidate: Any) -> dict[str, Any]:
  """src/lib/company-lookup/scb-suggestion.ts toCompanySuggestion: {orgNumber, name, city, legalEntityType, active},
  the SCB legal form code mapped to the TIC vocabulary (49 AB, 10 EF, 61 Ideell förening, ...) or None."""
  raise PortStub("src/lib/company-lookup/scb-suggestion.ts:toCompanySuggestion")
