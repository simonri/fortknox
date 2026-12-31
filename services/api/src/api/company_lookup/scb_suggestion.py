"""An SCB search row as the onboarding picker shows it (port of src/lib/company-lookup/scb-suggestion.ts)."""

from typing import Final

from api.company_lookup.types import CompanySuggestion
from api.parties.scb.client import SCB_LEGAL_FORM_SOLE_TRADER, ScbCandidate

# SCB's legal form codes the journey may act on, in the TIC vocabulary map_setup_entity_type and map_planned_legal_form read. 49, 10 and 61
# can be set up (a creation flag may still refuse 61); the rest are forms the journey stops on. Bank and insurance AB (41, 42) and every
# other code stay None: the user picks the form.
_LEGAL_ENTITY_TYPE_BY_SCB_CODE: Final = {
  "49": "AB",
  SCB_LEGAL_FORM_SOLE_TRADER: "EF",
  "61": "Ideell förening",
  "51": "Ekonomisk förening",
  "53": "Bostadsrättsförening",
  "62": "Samfällighetsförening",
  "31": "Handelsbolag eller kommanditbolag",
  "71": "Familjestiftelse",
  "72": "Annan stiftelse",
}


def to_company_suggestion(candidate: ScbCandidate) -> CompanySuggestion:
  return {
    "orgNumber": candidate.org_number,
    "name": candidate.name,
    "city": candidate.city,
    "legalEntityType": _LEGAL_ENTITY_TYPE_BY_SCB_CODE.get(candidate.legal_form_code or ""),
    "active": candidate.active,
  }
