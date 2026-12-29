"""Port of src/lib/import/__tests__/account-mapper.test.ts. applyMappingOverride and resolveAccountMatch are the web's:
apps/web/src/lib/import/account-mapper.test.ts."""

from typing import Any

import pytest
from api.accounts.bas_reference import get_bas_reference
from api.sie.account_mapper import get_mapping_stats, is_system_account, mappings_to_map, suggest_mappings, validate_mappings

NAMES = {
  "1510": "Kundfordringar",
  "1930": "Företagskonto",
  "2440": "Leverantörsskulder",
  "2640": "Ingående moms",
  "2641": "Debiterad ingående moms",
  "3001": "Försäljning varor 25%",
  "3002": "Försäljning varor 12%",
  "5010": "Lokalhyra",
  "6211": "Telekommunikation",
}
BAS = [{"account_number": number, "account_name": name} for number, name in NAMES.items()]


def suggest(*numbers: str, names: dict[str, str] | None = None, **options: Any) -> list[dict[str, Any]]:
  known = {**NAMES, "1241": "Personbilar", "3400": "Försäljning tjänster", "9999": "Okänt konto", "12345": "Felaktigt kontonummer", **(names or {})}
  return suggest_mappings([{"number": number, "name": known[number]} for number in numbers], options.pop("bas", BAS), **options)


def brief(mapping: dict[str, Any]) -> tuple[str, str, float, str]:
  return mapping["targetAccount"], mapping["targetName"], mapping["confidence"], mapping["matchType"]


def saved(source: str, name: str, target: str, match_type: str) -> list[dict[str, Any]]:
  return [{"source_account": source, "source_name": name, "target_account": target, "confidence": 1.0, "match_type": match_type}]


class TestSuggestMappings:
  def test_an_exact_match_is_certain(self) -> None:
    [mapping] = suggest("1510")
    assert brief(mapping) == ("1510", "Kundfordringar", 1.0, "exact")
    assert mapping["isOverride"] is False

  @pytest.mark.parametrize("number", ["9999", "9100", "12345"])
  def test_an_account_outside_the_bas_range_is_unmapped(self, number: str) -> None:
    """A class 9 account, or a number that is not four digits."""
    [mapping] = suggest(number, names={"9100": "Internt konto"})
    assert brief(mapping) == ("", "", 0, "manual")

  @pytest.mark.parametrize(("number", "name"), [("3400", "Försäljning tjänster"), ("1241", "Personbilar"), ("4599", "")])
  def test_an_account_in_the_range_but_not_the_reference_maps_to_itself(self, number: str, name: str) -> None:
    """Also a nameless one, which only #TRANS or #IB mentions (#2212)."""
    [mapping] = suggest(number, names={"4599": ""})
    assert brief(mapping) == (number, name, 0.7, "bas_range")

  def test_keeps_the_users_saved_choice(self) -> None:
    [mapping] = suggest("3400", existing_mappings=saved("3400", "Försäljning tjänster", "3001", "manual"))
    assert (mapping["targetAccount"], mapping["matchType"], mapping["isOverride"]) == ("3001", "manual", True)

  def test_takes_the_source_name_from_the_file_not_the_saved_choice(self) -> None:
    """Spiris swapped the names of 3541 and 3542 between 2022 and 2023: the saved name would say export beside an EU
    momskod."""
    [mapping] = suggest(
      "3541", names={"3541": "Faktureringsavgifter, EU-land"}, existing_mappings=saved("3541", "Faktureringsavgifter, export", "3541", "exact")
    )
    assert (mapping["sourceName"], mapping["targetAccount"], mapping["isOverride"]) == ("Faktureringsavgifter, EU-land", "3541", True)

  def test_the_least_certain_come_first(self) -> None:
    found = suggest("1510", "9999", "3400", "1930")
    assert [(mapping["sourceAccount"], mapping["confidence"]) for mapping in found] == [("9999", 0), ("3400", 0.7), ("1510", 1.0), ("1930", 1.0)]

  def test_several_accounts(self) -> None:
    found = suggest("1510", "3400", "5010")
    assert {mapping["sourceAccount"]: mapping["matchType"] for mapping in found if mapping["targetAccount"]} == {
      "1510": "exact",
      "3400": "bas_range",
      "5010": "exact",
    }

  def test_no_accounts(self) -> None:
    assert suggest() == []

  def test_the_group_header_2640_goes_to_2641(self) -> None:
    [mapping] = suggest("2640")
    assert (mapping["sourceAccount"], *brief(mapping)) == ("2640", "2641", "Debiterad ingående moms", 1.0, "exact")

  def test_2641_stays(self) -> None:
    assert suggest("2641")[0]["targetAccount"] == "2641"

  def test_an_empty_chart_leaves_the_bas_range(self) -> None:
    assert brief(suggest("1510", bas=[])[0]) == ("1510", "Kundfordringar", 0.7, "bas_range")

  def test_takes_the_bas_references_own_accounts(self) -> None:
    found = suggest("1510", "2440", "9999", bas=[get_bas_reference("1510"), get_bas_reference("2440")])
    assert {mapping["sourceAccount"]: mapping["confidence"] for mapping in found} == {"1510": 1.0, "2440": 1.0, "9999": 0}


class TestValidateMappings:
  @pytest.mark.parametrize("numbers", [("1510", "1930"), ("1510", "1241")])
  def test_valid_when_every_account_is_mapped(self, numbers: tuple[str, ...]) -> None:
    validation = validate_mappings(suggest(*numbers))
    assert (validation["valid"], validation["unmappedAccounts"]) == (True, [])

  def test_names_the_unmapped(self) -> None:
    validation = validate_mappings(suggest("1510", "9999"))
    assert (validation["valid"], validation["unmappedAccounts"]) == (False, ["9999"])

  def test_names_the_uncertain(self) -> None:
    uncertain = {**suggest("3400")[0], "targetAccount": "3001", "confidence": 0.3, "matchType": "class"}
    assert validate_mappings([uncertain])["lowConfidenceAccounts"] == ["3400"]


class TestMappingStats:
  def test_counts_the_mapped_and_the_unmapped(self) -> None:
    stats = get_mapping_stats(suggest("1510", "9999", "5010"))
    assert (stats["total"], stats["mapped"], stats["unmapped"]) == (3, 2, 1)

  def test_counts_each_kind_of_match(self) -> None:
    stats = get_mapping_stats(suggest("1510", "1241", "9999"))
    assert {kind: stats[kind] for kind in ("exact", "basRange", "manual", "name", "class")} == {
      "exact": 1,
      "basRange": 1,
      "manual": 1,
      "name": 0,
      "class": 0,
    }

  @pytest.mark.parametrize(("numbers", "average"), [(("1510", "1930", "9999"), 1.0), (("1510", "1241"), 0.85), (("9999",), 0)])
  def test_averages_the_confidence_of_the_mapped(self, numbers: tuple[str, ...], average: float) -> None:
    assert get_mapping_stats(suggest(*numbers))["averageConfidence"] == average


@pytest.mark.parametrize(("numbers", "expected"), [(("1510", "1930"), {"1510": "1510", "1930": "1930"}), (("1510", "9999"), {"1510": "1510"})])
def test_the_lookup_holds_the_mapped_accounts(numbers: tuple[str, ...], expected: dict[str, str]) -> None:
  assert mappings_to_map(suggest(*numbers)) == expected


class TestSystemAccounts:
  @pytest.mark.parametrize(
    ("numbers", "expected"),
    [
      (("0099",), True),
      (("0001", "0500", "0999"), True),
      (("1000", "1510", "3001", "8999"), False),
      (("9000", "9999"), False),
      (("099", "00099", "abc", ""), False),
    ],
    ids=["fortnox 0099", "other 0xxx", "bas range", "class 9", "not four digits"],
  )
  def test_four_digits_below_1000(self, numbers: tuple[str, ...], expected: bool) -> None:
    assert {is_system_account(number) for number in numbers} == {expected}

  def test_without_them_every_account_is_mapped(self) -> None:
    numbers = ("0099", "1510", "1930")
    kept = [number for number in numbers if not is_system_account(number)]
    assert kept == ["1510", "1930"]
    assert all(mapping["targetAccount"] for mapping in suggest(*kept))
