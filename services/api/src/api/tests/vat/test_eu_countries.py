"""src/lib/vat/__tests__/eu-countries.test.ts."""

from api.vat.eu_countries import EU_COUNTRIES, is_eu_member_country


class TestIsEuMemberCountry:
  def test_is_true_for_every_listed_member_state_case_insensitive(self) -> None:
    assert len(EU_COUNTRIES) == 27
    for country in EU_COUNTRIES:
      assert is_eu_member_country(country["code"]) is True
      assert is_eu_member_country(country["code"].lower()) is True

  def test_counts_sweden_as_a_member(self) -> None:
    assert is_eu_member_country("SE") is True

  def test_is_false_for_non_eu_countries_and_unknown_codes(self) -> None:
    assert [is_eu_member_country(code) for code in ("US", "NO", "GB", "CH", "")] == [False] * 5
