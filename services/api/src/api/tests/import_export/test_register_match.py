"""Port of src/lib/import/shared/__tests__/register-match.test.ts."""

from typing import Any

import pytest
from api.sie.shared.register_match import (
  NAME_MATCH_POLICY,
  RegisterMatcher,
  customer_match_row,
  normalize_customer_number,
  normalize_name_for_match,
)

_EMPTY = {"org_number": None, "email": None, "customer_number": None}


def _record(id_: str, **values: Any) -> dict[str, Any]:
  return {"id": id_, "name": f"Kund {id_}", **_EMPTY, **values}


def _row(**values: Any) -> dict[str, Any]:
  return {"name": "Ny kund", **_EMPTY, **values}


def _found(matcher: RegisterMatcher, row: Any) -> str | None:
  match = matcher.find(row)
  return match.record["id"] if match else None


def _resolved(matcher: RegisterMatcher, row: Any, confirmed: str | None = None) -> str | None:
  record = matcher.resolve(row, confirmed)
  return record["id"] if record else None


class TestNormalizers:
  def test_customer_numbers_compare_trimmed_and_in_any_case(self) -> None:
    assert [normalize_customer_number(value) for value in (" K-001 ", "   ", None)] == ["k-001", None, None]

  def test_names_compare_trimmed_in_any_case_with_spaces_collapsed(self) -> None:
    assert [normalize_name_for_match(value) for value in ("  Acme   AB ", "")] == ["acme ab", None]


class TestMatcher:
  def test_asks_about_name_matches_by_default(self) -> None:
    assert NAME_MATCH_POLICY == "ask"

  def test_customer_number_comes_before_org_number_and_email(self) -> None:
    matcher = RegisterMatcher([_record("by-org", org_number="5560217780"), _record("by-email", email="a@b.se"), _record("by-number", customer_number="1001")])
    match = matcher.find(_row(customer_number="1001", email="A@B.se"))
    assert match is not None
    assert (match.record["id"], match.matched_by, match.possible) == ("by-number", "customer_number", False)

  def test_falls_back_to_org_number_then_email(self) -> None:
    matcher = RegisterMatcher([_record("by-org", org_number="556021-7780"), _record("by-email", email="a@b.se")])
    match = matcher.find(_row(customer_number="9", org_number="5560217780"))
    assert match is not None and match.matched_by == "org_number"
    assert _found(matcher, _row(email=" A@B.SE ")) == "by-email"

  def test_never_matches_across_two_org_numbers(self) -> None:
    matcher = RegisterMatcher([_record("other", customer_number="1001", org_number="5560217780", email="faktura@byra.se")])
    assert _found(matcher, _row(customer_number="1001", org_number="5562345678")) is None
    assert _found(matcher, _row(email="faktura@byra.se", org_number="5562345678")) is None
    # None on one side is no conflict.
    assert _found(matcher, _row(customer_number="1001")) == "other"

  def test_narrows_a_shared_customer_number_with_the_later_keys(self) -> None:
    matcher = RegisterMatcher([_record("acme", name="Acme AB", customer_number="5"), _record("beta", name="Beta AB", customer_number="5")])
    match = matcher.find(_row(name="beta ab", customer_number="5"))
    assert match is not None
    assert (match.record["id"], match.matched_by, match.possible) == ("beta", "customer_number", False)

  def test_a_later_key_only_narrows_what_the_first_one_found(self) -> None:
    records = [_record(id_, name=name, customer_number=number) for id_, name, number in (("a", "Acme AB", "5"), ("b", "Beta AB", "5"), ("c", "Cello AB", "6"))]
    assert _found(RegisterMatcher(records), _row(name="Cello AB", customer_number="5")) == "a"

  def test_takes_the_first_record_when_nothing_narrows_a_shared_key(self) -> None:
    matcher = RegisterMatcher([_record("first", org_number="5560217780"), _record("second", org_number="5560217780")])
    assert _found(matcher, _row(org_number="5560217780")) == "first"

  def test_a_name_match_is_only_possible_until_confirmed(self) -> None:
    matcher = RegisterMatcher([_record("anna", name="Anna  Svensson")])
    row = _row(name="anna svensson")
    match = matcher.find(row)
    assert match is not None
    assert (match.record["id"], match.matched_by, match.possible) == ("anna", "name", True)
    assert _resolved(matcher, row) is None
    assert _resolved(matcher, row, "anna") == "anna"

  def test_does_not_flag_a_same_name_record_with_another_org_number(self) -> None:
    matcher = RegisterMatcher([_record("x", name="Acme AB", org_number="5560217780")])
    assert matcher.find(_row(name="Acme AB", org_number="5562345678")) is None

  def test_resolves_a_name_match_by_itself_under_the_auto_policy(self) -> None:
    matcher = RegisterMatcher([_record("anna", name="Anna Svensson")], name_policy="auto")
    match = matcher.find(_row(name="Anna Svensson"))
    assert match is not None and (match.matched_by, match.possible) == ("name", False)
    assert _resolved(matcher, _row(name="Anna Svensson")) == "anna"

  def test_a_definite_match_wins_over_the_confirmed_record(self) -> None:
    matcher = RegisterMatcher([_record("by-number", customer_number="7"), _record("named", name="Ny kund")])
    assert _resolved(matcher, _row(customer_number="7"), "named") == "by-number"

  def test_ignores_a_confirmed_id_that_is_no_record(self) -> None:
    assert _resolved(RegisterMatcher([_record("a")]), _row(), "someone-elses-id") is None

  def test_matches_a_record_added_later_in_the_batch(self) -> None:
    matcher = RegisterMatcher([])
    assert matcher.find(_row(customer_number="42")) is None
    matcher.add(_record("created", customer_number="42"))
    assert _resolved(matcher, _row(customer_number=" 42 ")) == "created"

  def test_stops_matching_on_a_value_an_update_in_the_batch_replaced(self) -> None:
    matcher = RegisterMatcher([_record("x", email="old@b.se")])
    matcher.add(_record("x", email="new@b.se"))
    assert _found(matcher, _row(email="old@b.se")) is None
    assert _found(matcher, _row(email="new@b.se")) == "x"


class TestOrgNumberKey:
  @pytest.mark.parametrize("written", ["165566778899", "556677-8899", "16556677-8899"])
  def test_finds_the_stored_number_in_any_swedish_form(self, written: str) -> None:
    assert _found(RegisterMatcher([_record("a", org_number="5566778899")]), _row(org_number=written)) == "a"

  def test_finds_a_sole_trader_stored_in_10_digits_from_the_century_form(self) -> None:
    assert _found(RegisterMatcher([_record("a", org_number="800374-0118")]), _row(org_number="198003740118")) == "a"

  def test_keeps_foreign_numbers_with_the_same_digits_apart(self) -> None:
    matcher = RegisterMatcher([_record("be", org_number="BE5566778899")])
    assert _found(matcher, _row(org_number="FR5566778899")) is None
    assert _found(matcher, _row(org_number="be 5566778899")) == "be"


class TestCustomerMatchRow:
  # Synthetic, never a real one.
  PERSONAL_NUMBER = "19900101-1234"

  def test_an_individuals_personnummer_never_matches_as_an_org_number(self) -> None:
    matcher = RegisterMatcher([_record("legacy", org_number=self.PERSONAL_NUMBER), _record("by-email", email="a@b.se")])
    individual = _row(org_number=self.PERSONAL_NUMBER, customer_type="individual")
    assert customer_match_row(individual) == {**individual, "org_number": None}
    assert matcher.find(customer_match_row(individual)) is None
    match = matcher.find(customer_match_row({**individual, "email": "a@b.se"}))
    assert match is not None and match.matched_by == "email"

  def test_a_business_keeps_its_org_number(self) -> None:
    business = _row(org_number="5560217780", customer_type="swedish_business")
    assert customer_match_row(business) is business


class TestIndividualsAndBusinesses:
  FIRM = _record(
    "firm", name="Bengtsson Bygg AB", customer_type="swedish_business", org_number="5560217780", email="shared@b.se", customer_number="1001"
  )
  PERSON = _record("person", name="Bertil Bengtsson", customer_type="individual", email="shared@b.se", customer_number="2001")

  @staticmethod
  def _individual(**values: Any) -> Any:
    return customer_match_row(_row(customer_type="individual", **values))

  @staticmethod
  def _business(**values: Any) -> Any:
    return customer_match_row(_row(org_number="5566778899", customer_type="swedish_business", **values))

  # The name is not even offered as a possible duplicate.
  @pytest.mark.parametrize("values", [{"email": "shared@b.se"}, {"customer_number": "1001"}, {"name": "Bengtsson Bygg AB"}])
  def test_an_individual_never_matches_a_business_with_an_org_number(self, values: dict[str, str]) -> None:
    assert RegisterMatcher([self.FIRM]).find(self._individual(**values)) is None

  @pytest.mark.parametrize("values", [{"email": "shared@b.se"}, {"customer_number": "2001"}, {"name": "Bertil Bengtsson"}])
  def test_a_business_with_an_org_number_never_matches_an_individual(self, values: dict[str, str]) -> None:
    assert RegisterMatcher([self.PERSON]).find(self._business(**values)) is None

  def test_a_confirmation_cannot_merge_the_two_either(self) -> None:
    assert _resolved(RegisterMatcher([self.FIRM]), self._individual(), "firm") is None
    assert _resolved(RegisterMatcher([self.PERSON]), self._business(), "person") is None

  def test_an_individual_still_matches_an_individual_and_a_business_without_an_org_number(self) -> None:
    matcher = RegisterMatcher([self.FIRM, self.PERSON, _record("no-org", customer_type="swedish_business", email="firm@b.se")])
    # The shared e-mail finds the individual, not the business.
    assert _found(matcher, self._individual(email="shared@b.se")) == "person"
    assert _found(matcher, self._individual(email="firm@b.se")) == "no-org"

  def test_leaves_rows_without_a_customer_type_alone(self) -> None:
    supplier = _record("s1", org_number="5560217780", email="shared@b.se")
    assert _found(RegisterMatcher([supplier]), _row(email="shared@b.se")) == "s1"
