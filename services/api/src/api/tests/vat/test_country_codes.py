"""src/lib/vat/__tests__/country-codes.test.ts. getCountryOptions sorts with Intl.Collator for the forms and lives in the web copy
(apps/web/src/lib/vat/country-codes.test.ts); its list is COUNTRY_OPTIONS, tested here."""

import pytest
from api.vat.country_codes import (
  COUNTRY_OPTIONS,
  check_country_consistency,
  country_permits_reverse_charge,
  default_country_for_party,
  get_country_name,
  is_eu_trade_vat_prefix,
  normalize_country_code,
  vat_number_country_prefix,
  vat_prefix_for_country,
)
from api.vat.eu_countries import EU_COUNTRIES


class TestNormalizeCountryCode:
  def test_passes_a_well_formed_code_through_uppercased_and_trimmed(self) -> None:
    assert [normalize_country_code(value) for value in ("SE", "de", "  no ")] == ["SE", "DE", "NO"]

  def test_maps_the_vies_spelling_of_greece_and_the_customary_uk(self) -> None:
    assert normalize_country_code("EL") == "GR"
    assert normalize_country_code("UK") == "GB"

  @pytest.mark.parametrize(
    ("name", "code"),
    [
      ("Sweden", "SE"),
      ("Sverige", "SE"),
      ("Germany", "DE"),
      ("GERMANY", "DE"),
      ("Tyskland", "DE"),
      ("Deutschland", "DE"),
      ("Nederländerna", "NL"),
      ("United States of America", "US"),
      ("U.S.A.", "US"),
      ("Norway", "NO"),
    ],
  )
  def test_maps_the_names_the_customer_form_and_the_v1_api_used_to_write(self, name: str, code: str) -> None:
    """#2028."""
    assert normalize_country_code(name) == code

  def test_maps_every_swedish_and_english_name_in_the_option_list_to_its_code(self) -> None:
    for option in COUNTRY_OPTIONS:
      assert normalize_country_code(option["name"]) == option["code"]
      assert normalize_country_code(option["nameEn"]) == option["code"]

  def test_returns_none_for_empty_input_and_anything_it_does_not_know(self) -> None:
    assert [normalize_country_code(value) for value in (None, "", "   ", "Atlantis", "SWE", "S", "SE.")] == [None] * 7


class TestGetCountryName:
  def test_renders_a_code_in_the_requested_language_and_falls_back_to_the_value(self) -> None:
    assert get_country_name("DE", "sv") == "Tyskland"
    assert get_country_name("DE", "en") == "Germany"
    assert get_country_name("Germany", "sv") == "Tyskland"
    assert get_country_name("AQ") == "AQ"
    assert get_country_name("Atlantis") == "Atlantis"
    assert get_country_name(None) == ""

  def test_offers_all_27_eu_members_and_every_option_once(self) -> None:
    codes = [option["code"] for option in COUNTRY_OPTIONS]
    assert len(set(codes)) == len(codes)
    assert {country["code"] for country in EU_COUNTRIES} <= set(codes)


class TestVatNumberCountryPrefix:
  def test_reads_the_leading_two_letters_ignoring_spaces_dots_and_dashes(self) -> None:
    numbers = ("DE811234567", " de 811 234 567", "ATU12345678", "EL123456789")
    assert [vat_number_country_prefix(number) for number in numbers] == ["DE", "DE", "AT", "EL"]

  def test_is_none_without_a_letter_prefix(self) -> None:
    assert [vat_number_country_prefix(number) for number in ("811234567", "", None)] == [None] * 3


class TestVatPrefixForCountry:
  def test_maps_greece_to_el_and_monaco_to_fr_and_knows_xi_as_an_eu_trade_prefix(self) -> None:
    assert [vat_prefix_for_country(code) for code in ("GR", "MC", "DE")] == ["EL", "FR", "DE"]
    assert [is_eu_trade_vat_prefix(prefix) for prefix in ("DE", "EL", "XI")] == [True] * 3
    assert [is_eu_trade_vat_prefix(prefix) for prefix in ("SE", "GB", "CH", None)] == [False] * 4


class TestDefaultCountryForParty:
  def test_is_se_for_swedish_types(self) -> None:
    assert default_country_for_party("swedish_business") == "SE"
    assert default_country_for_party("individual") == "SE"

  def test_derives_an_eu_business_country_from_the_vat_prefix_el_included(self) -> None:
    assert default_country_for_party("eu_business", "DE811234567") == "DE"
    assert default_country_for_party("eu_business", "EL123456789") == "GR"

  def test_has_nothing_to_derive_for_an_eu_business_without_a_usable_prefix(self) -> None:
    for number in ("811234567", "SE556677889901", "CHE123456789", None):
      assert default_country_for_party("eu_business", number) is None

  def test_never_guesses_for_a_non_eu_business(self) -> None:
    assert default_country_for_party("non_eu_business") is None
    assert default_country_for_party("non_eu_business", "GB123456789") is None


def _check(party_type: str, country: str | None, vat_number: str | None = None) -> str | None:
  return check_country_consistency(party_type=party_type, country=country, vat_number=vat_number)


class TestCheckCountryConsistency:
  def test_accepts_the_shapes_that_agree(self) -> None:
    assert _check("swedish_business", "SE") is None
    assert _check("individual", "SE") is None
    assert _check("individual", "NO") is None
    assert _check("eu_business", "DE", "DE811234567") is None
    assert _check("eu_business", "GR", "EL123456789") is None
    assert _check("eu_business", "DE", "811234567") is None
    assert _check("eu_business", "DE") is None
    assert _check("non_eu_business", "NO") is None
    assert _check("non_eu_business", "US") is None

  def test_refuses_the_2025_shape_eu_business_with_land_sverige(self) -> None:
    """#2025."""
    assert _check("eu_business", "SE", "DE811234567") == "EU_BUSINESS_COUNTRY_IS_SE"
    assert _check("eu_business", "Sweden") == "EU_BUSINESS_COUNTRY_IS_SE"

  def test_accepts_an_eu_vat_registration_outside_the_eu_and_monaco_under_the_french_prefix(self) -> None:
    assert _check("eu_business", "CH", "DE811234567") is None
    assert _check("eu_business", "GB", "XI123456789") is None
    assert _check("eu_business", "MC", "FR12345678901") is None
    assert _check("eu_business", "MC") is None
    assert _check("eu_business", "MC", "DE811234567") == "VAT_PREFIX_COUNTRY_MISMATCH"
    assert _check("eu_business", "GB", "GB123456789") == "EU_BUSINESS_REQUIRES_EU_COUNTRY"
    assert _check("eu_business", "CH", "SE556677889901") == "EU_BUSINESS_REQUIRES_EU_COUNTRY"

  def test_refuses_an_eu_business_outside_the_eu_without_an_eu_registration_and_a_non_eu_business_inside_it(self) -> None:
    assert _check("eu_business", "NO") == "EU_BUSINESS_REQUIRES_EU_COUNTRY"
    assert _check("non_eu_business", "DE") == "NON_EU_BUSINESS_REQUIRES_NON_EU_COUNTRY"
    assert _check("non_eu_business", "SE") == "NON_EU_BUSINESS_REQUIRES_NON_EU_COUNTRY"

  def test_refuses_a_swedish_business_abroad(self) -> None:
    assert _check("swedish_business", "DE") == "SWEDISH_BUSINESS_REQUIRES_SE"

  def test_refuses_a_vat_prefix_that_names_another_country_than_the_row(self) -> None:
    assert _check("eu_business", "FR", "DE811234567") == "VAT_PREFIX_COUNTRY_MISMATCH"
    assert _check("eu_business", "GR", "GR123456789") == "VAT_PREFIX_COUNTRY_MISMATCH"

  def test_has_nothing_to_say_when_the_country_is_missing_or_unmapped(self) -> None:
    assert _check("eu_business", None) is None
    assert _check("eu_business", "") is None
    assert _check("swedish_business", "Atlantis") is None


class TestCountryPermitsReverseCharge:
  def test_allows_any_country_other_than_sweden_by_code_or_by_legacy_name(self) -> None:
    # A VIES-validated number outweighs a non-EU address (Swiss company registered in Germany, Monaco, Northern Ireland).
    assert [country_permits_reverse_charge(value) for value in ("DE", "Germany", "gr", "CH", "MC", "GB")] == [True] * 6

  def test_refuses_sweden_only(self) -> None:
    """#2025."""
    assert [country_permits_reverse_charge(value) for value in ("SE", "Sweden", "Sverige")] == [False] * 3

  def test_does_not_block_on_an_unknown_country_that_is_the_consistency_checks_job(self) -> None:
    assert [country_permits_reverse_charge(value) for value in (None, "Deutschland (Bayern)")] == [True] * 2
