"""Port of src/lib/vat/__tests__/oss-accounts.test.ts."""

import math
from decimal import Decimal

import pytest
from api.vat.eu_countries import is_other_eu_country
from api.vat.oss_accounts import OSS_ALL_EU_COUNTRIES, is_oss_account_country, is_oss_vat_rate, oss_account_kind, suggest_oss_account


@pytest.mark.parametrize(("code", "other"), [("DE", True), ("fi", True), ("SE", False), ("NO", False), ("GB", False), ("EU", False)])
def test_another_eu_country_is_every_member_state_but_sweden(code: str, other: bool) -> None:
  assert is_other_eu_country(code) is other


class TestOssAccountKind:
  def test_reads_a_class_3_account_with_vat_code_oss_as_a_sales_account(self) -> None:
    assert oss_account_kind("3149", "oss") == "sales"
    assert oss_account_kind("3001", "standard_25") is None
    assert oss_account_kind("3106", None) is None

  def test_reads_a_26xx_account_other_than_2650_as_a_vat_account(self) -> None:
    assert oss_account_kind("2670") == "vat"
    assert oss_account_kind("2618") == "vat"
    for number in ("2650", "2710", "26711", "1930"):
      assert oss_account_kind(number) is None


def test_an_account_names_another_eu_country_in_capitals_and_eu_only_on_a_vat_account() -> None:
  assert is_oss_account_country("sales", "DE")
  assert is_oss_account_country("vat", "DE")
  assert is_oss_account_country("vat", OSS_ALL_EU_COUNTRIES)
  assert not is_oss_account_country("sales", OSS_ALL_EU_COUNTRIES)
  assert not is_oss_account_country("sales", "SE")
  assert not is_oss_account_country("sales", "NO")
  assert not is_oss_account_country("sales", "de")
  assert not is_oss_account_country("vat", "Tyskland")


def test_a_rate_is_a_percentage_above_0_and_below_100_with_at_most_two_decimals() -> None:
  for rate in (19, 25.5, 5.25, 25.55, Decimal("19.00")):
    assert is_oss_vat_rate(rate), rate
  for no_rate in (0, 100, -7, 19.123, math.nan, math.inf, "19", None, True):
    assert not is_oss_vat_rate(no_rate), no_rate


class TestSuggestOssAccount:
  @pytest.mark.parametrize(
    ("name", "country", "rate"),
    [
      ("Försäljning enl. OSS (Spanien 21%)", "ES", 21),
      ("Försäljning OSS Tyskland 19 %", "DE", 19),
      ("Fsg varor Finland 25,5%", "FI", Decimal("25.5")),
      ("Sales Netherlands 21 procent", "NL", 21),
      ("Försäljning Holland 9%", "NL", 9),
      ("OSS-försäljning (DE) 7 %", "DE", 7),
    ],
  )
  def test_reads_the_country_and_the_rate_an_account_name_states(self, name: str, country: str, rate: Decimal) -> None:
    assert suggest_oss_account(name) == {"country": country, "vat_rate": rate}

  def test_reads_a_vat_account_that_states_a_country_and_no_rate(self) -> None:
    assert suggest_oss_account("Utgående moms OSS Frankrike") == {"country": "FR", "vat_rate": None}

  @pytest.mark.parametrize(
    ("name", "country", "rate"),
    [
      ("Försäljning varor till annat EU-land, momspliktig", None, None),
      ("Försäljning Tyskland och Frankrike", None, None),
      ("Försäljning Tyskland 19% / 7%", "DE", None),
      # Sweden is never an OSS country, and Norway is outside the EU.
      ("Försäljning Sverige 25%", None, 25),
      ("Försäljning Norge 25%", None, 25),
    ],
  )
  def test_suggests_nothing_a_name_does_not_state_exactly_once(self, name: str, country: str | None, rate: int | None) -> None:
    assert suggest_oss_account(name) == {"country": country, "vat_rate": rate}

  @pytest.mark.parametrize(
    ("name", "rate"), [("Försäljning IT-tjänster OSS", None), ("Försäljning Nordirland 20%", 20), ("Försäljning DE 19%", 19), ("Påslag 7 procentenheter", None)]
  )
  def test_reads_whole_words_only(self, name: str, rate: int | None) -> None:
    assert suggest_oss_account(name) == {"country": None, "vat_rate": rate}
