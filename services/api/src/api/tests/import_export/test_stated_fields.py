"""What a register import row states, as against what its parser fills in (port of
src/lib/import/shared/__tests__/stated-fields.test.ts, 13 cases)."""

from typing import Any

import pytest
from api.sie.shared.stated_fields import StatedTypeAndCountry, says_only_company, stated_type, type_and_country_for_update, update_writes_type
from api.vat.country_codes import check_country_consistency


@pytest.mark.parametrize("cell", ["Företag", "foretag", " BUSINESS "])
def test_reads_a_company_of_no_named_kind(cell: str) -> None:
  assert says_only_company(cell) is True


@pytest.mark.parametrize("cell", [None, "", "AB", "EU", "Privat"])
def test_does_not_read_another_cell_so(cell: str | None) -> None:
  assert says_only_company(cell) is False


class TestStatedType:
  def test_is_business_for_a_word_for_any_company_also_where_a_kind_is_read_from_it(self) -> None:
    assert stated_type(only_company=True, names_type=True) == "business"
    assert stated_type(only_company=True, names_type=False) == "business"

  def test_is_type_for_a_cell_a_type_is_read_from_and_none_otherwise(self) -> None:
    assert stated_type(only_company=False, names_type=True) == "type"
    assert stated_type(only_company=False, names_type=False) is None


class TestUpdateWritesType:
  def test_writes_a_type_the_row_names(self) -> None:
    assert update_writes_type("type", "eu_business") is True

  def test_writes_a_bare_company_over_a_private_person_only(self) -> None:
    assert [update_writes_type("business", kind) for kind in ("individual", "eu_business", "swedish_business")] == [True, False, False]

  def test_never_writes_a_type_the_row_does_not_state(self) -> None:
    assert [update_writes_type(None, kind) for kind in ("individual", "eu_business")] == [False, False]


def pair_rule(party_type: str, country: str, writes: bool) -> str | None:
  """A pair breaks the rule when it is written and disagrees."""
  return check_country_consistency(party_type=party_type, country=country) if writes else None


EU, SWEDISH = ("eu_business", "DE"), ("swedish_business", "SE")


def update(record: tuple[str, str], **row: Any) -> tuple[dict[str, Any], str | None]:
  stated = StatedTypeAndCountry(**{"type": "swedish_business", "type_stated": None, "country": "SE", "country_stated": False, **row})
  answer = type_and_country_for_update(stated, *record, pair_rule)
  return dict(answer.write), answer.broken


class TestTypeAndCountryForUpdate:
  def test_writes_nothing_the_row_does_not_state(self) -> None:
    assert update(EU) == ({}, None)
    assert update(EU, type_stated="business") == ({}, None)

  def test_writes_what_the_row_states_when_the_pair_agrees(self) -> None:
    assert update(EU, country="AT", country_stated=True, type="eu_business") == ({"country": "AT"}, None)

  def test_takes_the_rows_type_for_a_stated_country_the_records_type_cannot_have(self) -> None:
    assert update(SWEDISH, type="eu_business", country="DE", country_stated=True) == ({"type": "eu_business", "country": "DE"}, None)

  def test_takes_the_rows_country_for_a_type_it_names_in_place_of_the_records(self) -> None:
    assert update(EU, type_stated="type") == ({"type": "swedish_business", "country": "SE"}, None)

  def test_never_fills_a_private_person_in_from_a_stated_country(self) -> None:
    assert update(SWEDISH, type="individual", country="DE", country_stated=True) == ({"country": "DE"}, "SWEDISH_BUSINESS_REQUIRES_SE")

  def test_answers_what_breaks_beside_what_the_row_states(self) -> None:
    named = update(EU, type_stated="type", country="DE", country_stated=True)
    assert named == ({"type": "swedish_business", "country": "DE"}, "SWEDISH_BUSINESS_REQUIRES_SE")
    assert update(SWEDISH, type="eu_business", type_stated="type") == ({"type": "eu_business"}, "EU_BUSINESS_COUNTRY_IS_SE")
