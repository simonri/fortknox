"""SCB rows as picker suggestions (port of src/lib/company-lookup/__tests__/scb-suggestion.test.ts)."""

from typing import Any

from api.company_lookup.scb_suggestion import to_company_suggestion
from api.parties.scb.client import ScbCandidate


def candidate(**over: Any) -> ScbCandidate:
  values: dict[str, Any] = {
    "org_number": "5566778899",
    "name": "Testbrand AB",
    "city": "Malmö",
    "industry": None,
    "legal_form": "Aktiebolag",
    "legal_form_code": "49",
    "status": "Är verksam",
    "active": True,
  }
  return ScbCandidate(**{**values, **over})


def legal_entity_type(code: str | None) -> str | None:
  return to_company_suggestion(candidate(legal_form_code=code))["legalEntityType"]


class TestToCompanySuggestion:
  def test_maps_the_forms_the_journey_sets_up_and_leaves_the_rest_to_the_user(self) -> None:
    assert to_company_suggestion(candidate())["legalEntityType"] == "AB"
    assert legal_entity_type("10") == "EF"
    assert legal_entity_type("61") == "Ideell förening"
    # Insurance AB, bank AB: not a plain AB, and not a planned form either.
    for code in ("42", "41", None):
      assert legal_entity_type(code) is None, code

  def test_names_the_planned_forms_so_the_journey_can_stop_on_them_instead_of_offering_the_picker(self) -> None:
    assert legal_entity_type("51") == "Ekonomisk förening"
    assert legal_entity_type("53") == "Bostadsrättsförening"
    assert legal_entity_type("62") == "Samfällighetsförening"
    assert legal_entity_type("72") == "Annan stiftelse"

  def test_carries_only_what_the_picker_shows_plus_the_number_it_resolves_to(self) -> None:
    assert to_company_suggestion(candidate(active=False)) == {
      "orgNumber": "5566778899",
      "name": "Testbrand AB",
      "city": "Malmö",
      "legalEntityType": "AB",
      "active": False,
    }
